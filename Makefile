.PHONY: lab-up plan up down status destroy-check load-test kaggle-sweep kaggle-quant kaggle-routing

# The laptop holds one model at a time. On a bigger host: make lab-up LAB_MODELS="small chat"
LAB_MODELS ?= small
KIND = kind-llm-w7

lab-up:
	@test "$$(kubectl config current-context)" = $(KIND) || { echo 'kubectl is not on $(KIND)' >&2; exit 1; }
	@kubectl --context $(KIND) -n week7 get secret r2-creds -o name
	@for m in $(LAB_MODELS); do \
	  helm --kube-context $(KIND) -n week7 upgrade --install vllm-$$m charts/vllm -f lab/values/$$m-cpu.yaml --wait --timeout 20m || exit 1; \
	done
	@kubectl --context $(KIND) -n week7 apply -f lab/gateway.yaml
	@kubectl --context $(KIND) -n week7 rollout status deployment/gateway --timeout=3m
	@kubectl --context $(KIND) -n monitoring apply -f monitoring/servicemonitors.yaml

plan up down status destroy-check:
	@bash scripts/week7-cloud.sh $@

load-test:
	@case "$$ROUTE" in direct|gateway) ;; *) echo 'Set ROUTE=direct or gateway' >&2; exit 1;; esac
	@"$${VLLM_PY:?}" kaggle/week7.py "$$ROUTE" "$${CHAT_REV:?}" "$${OUT:?}" --caps $${CAPS:?}

# free Kaggle T4 runs: push a private kernel, poll, fetch to kaggle/out/<slug>/. see kaggle/README.md
kaggle-sweep:
	@bash scripts/kaggle-run.sh sweep.py llm-wk5-sweep

kaggle-quant:
	@bash scripts/kaggle-run.sh quant.py llm-wk6-quant 7200

kaggle-routing:
	@bash scripts/kaggle-run.sh week9.py llm-wk9-routing 5400

.PHONY: models-upload cold-start

models-upload:
	@bash scripts/models-upload.sh

cold-start:
	@bash scripts/cold-start.sh
