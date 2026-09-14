#!/usr/bin/env python
"""Тесты скилла claude-limits: python test_limits.py (без фреймворков).

Покрывают ровно те баги, из-за которых агент умирал на лимите или сажал API
в 429: limits.py никогда не ходит в /api/oauth/usage сама (только читает
кэш abtop-поллера, а при мёртвом поллере пытается его поднять), --wait
переживает мёртвый/недостижимый поллер, гвард пропускает зрение
(Read/BashOutput) и подсказывает hop в хаб-табе.
Сеть не трогается: _poller_alive/_start_poller/fetch подменяются.
"""
import contextlib, io, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import limits  # noqa: E402

TMP = tempfile.mkdtemp(prefix="claude_limits_test_")
GUARD = os.path.join(HERE, "limit_guard.py")
ok = 0


def check(cond, name):
    global ok
    assert cond, "FAIL: " + name
    ok += 1
    print("ok  " + name)


# ---------------------------------------------------------------- limits.py

def write_disk_cache(age_sec, pct=42, reset_in=600, scoped=None):
    """То, что пишет демон abtop-usage-poller.py в abtop-rate-limits.json."""
    now = int(time.time())
    j = {"source": "test", "updated_at": now - age_sec, "fetched_at": now - age_sec,
         "five_hour": {"used_percentage": pct, "resets_at": now + reset_in},
         "seven_day": {"used_percentage": 7, "resets_at": now + 86400}}
    if scoped:
        j["scoped"] = scoped
    p = os.path.join(TMP, "abtop-rate-limits.json")
    with open(p, "w") as f:
        json.dump(j, f)
    limits.CACHE_FILE = p


def boom(*a, **k):
    raise AssertionError("poller was probed, but the disk cache was fresh")


def test_fresh_cache_wins():
    write_disk_cache(age_sec=10, pct=42,
                     scoped=[{"label": "Opus", "used_percentage": 88, "resets_at": 1}])
    limits._poller_alive = boom
    limits._start_poller = boom
    d, err = limits.fetch()
    check(err is None and d["five_hour"]["used_percentage"] == 42, "fresh disk cache beats poller check")
    check(set(d) == {"updated_at", "five_hour", "seven_day"}
          and set(d["five_hour"]) == {"used_percentage", "resets_at", "scope"},
          "--json structure unchanged")
    check(d["seven_day"]["used_percentage"] == 88 and d["seven_day"]["scope"] == "Opus",
          "scoped weekly cap is the binding one")


def test_stale_cache_poller_alive_waits():
    write_disk_cache(age_sec=9999)
    limits._poller_alive = lambda: True
    limits._start_poller = boom
    d, err = limits.fetch()
    check(d is None and err == "poller-stale",
          "stale cache + live poller: wait for its next tick, never call the API ourselves")


def test_stale_cache_poller_dead_gets_restarted():
    write_disk_cache(age_sec=9999)
    limits._poller_alive = lambda: False
    limits._start_poller = lambda: True
    d, err = limits.fetch()
    check(d is None and err == "poller-was-down-restarted",
          "a dead poller is relaunched, this script still never fetches usage itself")


def test_stale_cache_poller_cannot_restart():
    write_disk_cache(age_sec=9999)
    limits._poller_alive = lambda: False
    limits._start_poller = lambda: False
    d, err = limits.fetch()
    check(d is None and err == "poller-down-could-not-restart",
          "an unrestartable poller is reported as an error, never papered over with a direct API call")


def run_wait(win="five_hour"):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        limits.wait(win)
    return buf.getvalue()


def test_wait_survives_dead_poller_until_relaunched():
    now = time.time()
    done = {"updated_at": int(now),
            "five_hour": {"used_percentage": 3, "resets_at": now - 60, "scope": None},
            "seven_day": {"used_percentage": 7, "resets_at": now + 8600, "scope": None}}
    seq = [(None, "poller-was-down-restarted"), (done, None)]
    limits.fetch = lambda *a, **k: seq.pop(0)
    limits._from_cache = lambda max_age=None: None
    slept, real = [], time.sleep
    time.sleep = slept.append
    try:
        out = run_wait()
    finally:
        time.sleep = real
    check("reset done" in out and slept, "poller being dead on the first fetch does not kill --wait")


def test_wait_uses_cached_reset_without_api():
    target = time.time() + 3600
    now = time.time()
    done = {"updated_at": int(now),
            "five_hour": {"used_percentage": 3, "resets_at": now - 60, "scope": None},
            "seven_day": {"used_percentage": 7, "resets_at": now + 8600, "scope": None}}
    seq = [(None, "poller-stale"), (done, None)]
    limits.fetch = lambda *a, **k: seq.pop(0)
    limits._from_cache = lambda max_age=None: {"five_hour": {"resets_at": target}}
    limits.CACHE_FILE = os.path.join(TMP, "does-not-exist.json")  # retry loop can't read it -> falls through fast
    woke = []
    limits._sleep_until = woke.append
    slept, real = [], time.sleep
    time.sleep = slept.append
    try:
        out = run_wait()
    finally:
        time.sleep = real
    check(woke and abs(woke[0] - (target + 5)) < 1 and "reset done" in out,
          "--wait sleeps to the resets_at cached on disk while the poller is stale")


def test_wait_uses_forced_fetch_after_retries_exhausted():
    """Регрессия (TickTick, 2026-09-07): после пересечения resets_at первый же fetch()
    мог вернуть тот же протухший диск-кэш поллера (до 300с, поллер ещё не успел
    отписать новое окно) — и --wait печатал 'reset done' со СТАРЫМ процентом
    (наблюдалось вживую: 'reset done: 5h=90%' сразу же снова блокировался гвардом).
    Раньше это чинилось форсированным живым API-запросом; теперь --wait вообще не
    имеет права ходить в API — после исчерпания дисковых ретраев решение отдаётся
    fetch(cache_max_age=0) (жив/поднят поллер), и именно её результат обязан
    победить протухший снэпшот."""
    now = time.time()
    stale = {"updated_at": int(now),
             "five_hour": {"used_percentage": 90, "resets_at": now + 2, "scope": None},
             "seven_day": {"used_percentage": 7, "resets_at": now + 8600, "scope": None}}
    fresh = {"updated_at": int(now),
             "five_hour": {"used_percentage": 3, "resets_at": now + 18000, "scope": None},
             "seven_day": {"used_percentage": 7, "resets_at": now + 8600, "scope": None}}

    def fake_fetch(cache_max_age=limits.CACHE_TTL):
        return (fresh, None) if cache_max_age == 0 else (stale, None)
    limits.fetch = fake_fetch
    limits._from_cache = lambda max_age=None: None
    limits._sleep_until = lambda target: None
    limits.CACHE_FILE = os.path.join(TMP, "does-not-exist.json")  # retry loop can't read it -> falls through
    slept, real = [], time.sleep
    time.sleep = slept.append
    try:
        out = run_wait()
    finally:
        time.sleep = real
    check("reset done" in out, "--wait slept then declared reset done")
    check("90%" not in out and "3%" in out,
          "the forced fetch(cache_max_age=0) result wins over the stale pre-reset snapshot")


def test_wait_gives_up_only_on_unrestartable_poller():
    limits.fetch = lambda *a, **k: (None, "poller-down-could-not-restart")
    limits._from_cache = lambda max_age=None: None
    try:
        run_wait()
        check(False, "an unrestartable poller exits 1")
    except SystemExit as e:
        check(e.code == 1, "poller-down-could-not-restart is the only fatal --wait error")


# ------------------------------------------------------------ limit_guard.py

CFG = os.path.join(TMP, ".claude-testprof")   # без .credentials.json -> limits.py не полезет в сеть
GCACHE = os.path.join(TMP, "limit_guard_testprof.json")


def guard(tool_name="Bash", tool_input=None, hub=None, stdin=None, pct=92):
    env = dict(os.environ)
    for k in ("TMPDIR", "TEMP", "TMP"):
        env[k] = TMP
    env["CLAUDE_CONFIG_DIR"] = CFG
    env["LIMIT_GUARD_WAIT"] = "85"
    env["LIMIT_GUARD_ARM"] = "200"        # чтобы тест не регистрировал scheduled task
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("LIMIT_GUARD_OFF", None)
    env.pop("HUB_TERM_ID", None)
    if hub:
        env["HUB_TERM_ID"] = hub
    if pct is None:
        if os.path.exists(GCACHE):
            os.remove(GCACHE)
    else:
        with open(GCACHE, "w") as f:
            json.dump({"ts": time.time(), "pct": pct, "rmin": 40}, f)
    if stdin is None:
        stdin = json.dumps({"tool_name": tool_name, "session_id": "s1",
                            "tool_input": tool_input or {"command": "npm test"}})
    p = subprocess.run([sys.executable, GUARD], input=stdin, env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    return p.returncode, (p.stderr or "")


def test_guard_lets_the_agent_see():
    for t in ("Read", "BashOutput", "TaskOutput"):
        rc, _ = guard(tool_name=t, tool_input={"file_path": "x.log"})
        check(rc == 0, f"{t} is not blocked at 92%")
    rc, err = guard(tool_name="Bash")
    check(rc == 2 and "limit-guard" in err, "working Bash call is blocked (exit 2)")
    rc, _ = guard(tool_name="Bash", tool_input={"command": "python limits.py"})
    check(rc == 0, "own limits.py call is not blocked")


def test_guard_hop_hint():
    rc, err = guard(hub="term-7")
    check(rc == 2 and "hop-request" in err and "term-7" in err,
          "hop command shown when HUB_TERM_ID is set")
    check(err.index("hop-request") < err.index("--wait"), "hop comes before --wait")
    rc, err = guard()
    check(rc == 2 and "hop-request" not in err, "no hop hint without HUB_TERM_ID")


def test_guard_lets_the_hop_curl_through():
    # Регрессия: гвард подсказывает hop-request, но раньше блокировал саму curl-команду
    # тем же гвардом на следующем тул-колле — агент не мог ни спастись, ни ждать осмысленно.
    cmd = ('curl -s -X POST http://127.0.0.1:7788/api/multi/hop-request '
           '-H "content-type: application/json" -d "{\\"term_id\\":\\"term-7\\"}"')
    rc, _ = guard(hub="term-7", tool_input={"command": cmd})
    check(rc == 0, "hop-request curl call itself is not blocked")


def test_guard_fails_open():
    for name, stdin in (("broken json", "{not json"), ("empty stdin", "")):
        rc, err = guard(stdin=stdin)
        check(rc in (0, 2) and "Traceback" not in err, f"{name}: no crash")
    rc, err = guard(pct=None)      # нет кэша, нет creds -> процент неизвестен
    check(rc == 0 and "Traceback" not in err, "unknown usage fails open (allow)")


if __name__ == "__main__":
    try:
        for fn in (test_fresh_cache_wins, test_stale_cache_poller_alive_waits,
                   test_stale_cache_poller_dead_gets_restarted,
                   test_stale_cache_poller_cannot_restart,
                   test_wait_survives_dead_poller_until_relaunched,
                   test_wait_uses_cached_reset_without_api,
                   test_wait_uses_forced_fetch_after_retries_exhausted,
                   test_wait_gives_up_only_on_unrestartable_poller,
                   test_guard_lets_the_agent_see, test_guard_hop_hint,
                   test_guard_lets_the_hop_curl_through, test_guard_fails_open):
            fn()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{ok} checks passed")
