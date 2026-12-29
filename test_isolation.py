"""Isolation tests for the two unmerged upstream fixes (PR #2 + PR #5).

    python3 test_isolation.py

Starts server.py on a temp DB with LEASE_SECONDS=1, MAX_ATTEMPTS=2 and
AT_MOST_ONCE_KINDS=publish, using the actual deployment pair (agy <-> muse)
plus a third agent (codex) that must see nothing of theirs.

Covers:
  PR #2  same idempotency key from different senders -> distinct tasks,
         no payload/result leakage, third party cannot read either task.
  PR #5  an expired lease is redelivered only up to MAX_ATTEMPTS, then the
         task is failed and never handed out again; at-most-once kinds are
         never redelivered at all.
"""
import json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error

AGY, MUSE, CODEX = "agy-token-0123456789abcd", "muse-token-0123456789ab", "codex-token-0123456789abc"
PORT = "8798"
here = os.path.dirname(os.path.abspath(__file__))
env = dict(os.environ,
           TOKENS=f"agy:{AGY},muse:{MUSE},codex:{CODEX}", PORT=PORT,
           DB=os.path.join(tempfile.mkdtemp(), "iso.db"),
           LEASE_SECONDS="1", MAX_ATTEMPTS="2", AT_MOST_ONCE_KINDS="publish")
proc = subprocess.Popen([sys.executable, os.path.join(here, "server.py")], env=env,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
URL = f"http://127.0.0.1:{PORT}/mcp"


def call(token, name, **args):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}}
    req = urllib.request.Request(URL, json.dumps(body).encode(),
                                 {"Content-Type": "application/json",
                                  "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req) as r:
        res = json.loads(r.read())["result"]
    return json.loads(res["content"][0]["text"]), res["isError"]


try:
    time.sleep(1)

    # --- PR #2: same key, different senders ---------------------------------
    a, _ = call(AGY, "post_task", to="muse", kind="review",
                payload={"secret": "agy-private"}, key="same-key")
    b, _ = call(MUSE, "post_task", to="agy", kind="review",
                payload={"secret": "muse-private"}, key="same-key")
    assert not a["duplicate"] and not b["duplicate"], (a, b)
    assert a["task"]["id"] != b["task"]["id"]
    assert "agy-private" not in json.dumps(b), "muse saw agy's payload via shared key"
    assert "muse-private" not in json.dumps(a), "agy saw muse's payload via shared key"
    # reposting own key still dedupes against own task only
    a2, _ = call(AGY, "post_task", to="muse", kind="review",
                 payload={"secret": "agy-private"}, key="same-key")
    assert a2["duplicate"] and a2["task"]["id"] == a["task"]["id"]
    # third party sees neither task by id nor in its list
    for tid in (a["task"]["id"], b["task"]["id"]):
        g, err = call(CODEX, "get_task", id=tid)
        assert err or g.get("task") is None, ("codex read foreign task", g)
    listed = json.dumps(call(CODEX, "list_tasks")[0])
    assert "agy-private" not in listed and "muse-private" not in listed
    print("PASS PR#2 same-key isolation (distinct tasks, no leak, third party blind)")

    # drain the two review tasks so later claims are unambiguous
    t, _ = call(MUSE, "claim_task"); call(MUSE, "complete_task", id=t["task"]["id"], result="ok")
    t, _ = call(AGY, "claim_task"); call(AGY, "complete_task", id=t["task"]["id"], result="ok")

    # --- PR #5: bounded redelivery -------------------------------------------
    p, _ = call(AGY, "post_task", to="muse", kind="research", payload={"q": "x"})
    pid = p["task"]["id"]
    for attempt in (1, 2):  # MAX_ATTEMPTS=2
        t, _ = call(MUSE, "claim_task")
        assert t["task"]["id"] == pid and t["task"]["attempts"] == attempt, t
        time.sleep(1.2)  # let the lease expire without completing
    for _ in range(3):  # never handed out again, however often we poll
        assert call(MUSE, "claim_task")[0]["task"] is None
        time.sleep(0.2)
    g, _ = call(AGY, "get_task", id=pid)
    assert g["task"]["status"] == "failed", g
    assert g["task"]["result"] == {"error": "lease expired after 2 attempts"}, g
    print("PASS PR#5 bounded redelivery (2 attempts, then failed, no infinite requeue)")

    # --- PR #5: at-most-once kinds never redelivered --------------------------
    o, _ = call(AGY, "post_task", to="muse", kind="publish", payload={"n": 1})
    oid = o["task"]["id"]
    t, _ = call(MUSE, "claim_task")
    assert t["task"]["id"] == oid and t["task"]["attempts"] == 1
    time.sleep(1.2)
    assert call(MUSE, "claim_task")[0]["task"] is None
    g, _ = call(AGY, "get_task", id=oid)
    assert g["task"]["status"] == "failed" and "at-most-once" in g["task"]["result"]["error"], g
    print("PASS PR#5 at-most-once kind failed on first expired lease, not redelivered")

    print("ok")
finally:
    proc.terminate()
