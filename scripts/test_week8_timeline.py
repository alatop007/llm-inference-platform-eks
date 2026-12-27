from datetime import datetime

from scripts.week8_timeline import NODE, POD, Log, prom, snapshot


def at(clock):
    return datetime.fromisoformat(f"2026-12-27T{clock}+00:00")


def item(kind, name, *conditions, release="vllm-small"):
    return {"kind": kind, "metadata": {"name": name, "creationTimestamp": "2026-12-27T22:00:00Z",
                                       "labels": {"app.kubernetes.io/instance": release}},
            "status": {"conditions": [dict(type=t, status=s, lastTransitionTime=f"2026-12-27T22:{when}Z", message=m)
                                      for t, s, when, m in conditions]}}


def test_steps_come_out_in_time_order_across_pods_and_nodes():
    log = Log()
    log.see("pod", [item("Pod", "a", ("PodScheduled", "False", "00:01", "0/1 nodes: 1 Insufficient cpu. no claims"))],
            POD, at("22:00:02"))
    log.see("node", [item("NodeClaim", "n", ("Launched", "True", "00:03", ""), ("Registered", "Unknown", "00:03", ""))],
            NODE, at("22:00:04"))
    log.see("pod", [item("Pod", "a", ("PodScheduled", "True", "01:30", ""))], POD, at("22:01:31"))
    assert [(f"{when:%M:%S}", text) for when, text in log.since(at("22:00:00"))] == [
        ("00:00", "pod a created"), ("00:00", "node n created"),
        ("00:01", "pod a pending: 0/1 nodes: 1 Insufficient cpu"),
        ("00:03", "node n launched"), ("01:30", "pod a scheduled")]


def test_steps_in_the_same_second_keep_their_real_order():
    log = Log()
    log.see("pod", [item("Pod", "a", ("Ready", "True", "01:00", ""), ("Initialized", "True", "01:00", ""),
                         ("PodScheduled", "True", "01:00", ""))], POD, at("22:01:00"))
    assert [text for _, text in log.since(at("22:01:00"))] == ["pod a scheduled", "pod a model fetched", "pod a ready"]


def test_a_pod_that_goes_away_keeps_its_history():
    log = Log()
    log.see("pod", [item("Pod", "a", ("Ready", "True", "01:00", ""))], POD, at("22:01:00"))
    log.see("pod", [item("Pod", "a", ("Ready", "False", "02:00", ""))], POD, at("22:02:00"))
    log.see("pod", [], POD, at("22:02:02"))
    log.see("pod", [], POD, at("22:02:04"))
    assert [(f"{when:%M:%S}", text) for when, text in log.since(at("22:00:30"))] == [
        ("01:00", "pod a ready"), ("02:02", "pod a gone")]


def test_a_queue_that_empties_twice_is_logged_twice():
    log = Log()
    for clock in ("22:01:00", "22:05:00"):
        log.note(at(clock), "queue: 0 waiting")
    assert len(log.since(at("22:00:00"))) == 2


def test_a_dropped_prometheus_forward_gives_a_blank_reading():
    assert prom("http://127.0.0.1:1", "up") == ""


def test_only_this_release_is_counted():
    deploy = {"kind": "Deployment", "metadata": {"name": "vllm-small"}, "spec": {"replicas": 2},
              "status": {"readyReplicas": 1}}
    other = {"kind": "Deployment", "metadata": {"name": "gateway"}, "spec": {"replicas": 5}, "status": {}}
    hpa = {"kind": "HorizontalPodAutoscaler", "spec": {"scaleTargetRef": {"name": "vllm-small"}},
           "status": {"desiredReplicas": 2}}
    joined = item("NodeClaim", "n1", ("Registered", "True", "01:00", ""))
    starting = item("NodeClaim", "n2", ("Registered", "Unknown", "01:00", ""))
    state, pods, claims = snapshot([other, deploy, hpa, item("Pod", "a"), item("Pod", "b", release="vllm-chat"),
                                    joined, starting], "vllm-small")
    assert state == dict(wanted=2, replicas=2, ready=1, nodes=1)
    assert [p["metadata"]["name"] for p in pods] == ["a"] and len(claims) == 2
