from scripts.week8_timeline import pod_stages, snapshot, why_pending


def pod(name, *conditions, release="vllm-small"):
    return {"kind": "Pod", "metadata": {"name": name, "creationTimestamp": "2026-12-27T22:00:00Z",
                                        "labels": {"app.kubernetes.io/instance": release}},
            "status": {"conditions": [dict(type=t, status=s, lastTransitionTime=f"2026-12-27T22:{at}Z", message=m)
                                      for t, s, at, m in conditions]}}


def test_stages_count_only_what_the_pod_has_reached():
    p = pod("a", ("PodScheduled", "True", "00:45", ""), ("Initialized", "True", "01:05", ""),
            ("Ready", "False", "00:45", ""))
    assert pod_stages(p) == {"scheduled": 45, "model fetched": 65}


def test_pending_reason():
    p = pod("a", ("PodScheduled", "False", "00:00", "0/1 nodes are available: 1 Insufficient cpu. no new claims"))
    assert why_pending(p) == "0/1 nodes are available: 1 Insufficient cpu"
    assert pod_stages(p) == {}


def test_only_this_release_is_counted():
    deploy = {"kind": "Deployment", "metadata": {"name": "vllm-small"}, "spec": {"replicas": 2},
              "status": {"readyReplicas": 1}}
    other = {"kind": "Deployment", "metadata": {"name": "gateway"}, "spec": {"replicas": 5}, "status": {}}
    hpa = {"kind": "HorizontalPodAutoscaler", "spec": {"scaleTargetRef": {"name": "vllm-small"}},
           "status": {"desiredReplicas": 2}}
    state, pods = snapshot([other, deploy, hpa, pod("a"), pod("b", release="vllm-chat")], "vllm-small")
    assert state == dict(wanted=2, replicas=2, ready=1) and [p["metadata"]["name"] for p in pods] == ["a"]
