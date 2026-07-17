.PHONY: check deploy smoke release release-plan status progress sync-frontend subdialog-handoffs ops-preflight install-release-tool

SMOKE_KEYWORD ?= appVersion
SMOKE_SN ?= 0105222506020185
ZHIKU_RELEASE_ALLOW_DIRTY ?= 0

export SMOKE_KEYWORD
export SMOKE_SN
export ZHIKU_RELEASE_ALLOW_DIRTY

sync-frontend:
	cp deploy/frontend/index.html deploy/frontend/app.html

check:
	scripts/check_project.sh

deploy:
	python3 scripts/zhiku_release.py release --confirm-production

smoke:
	python3 scripts/smoke_cloud.py

release:
	python3 scripts/zhiku_release.py release --confirm-production

release-plan:
	python3 scripts/zhiku_release.py plan

status:
	python3 scripts/cloud_status.py

progress:
	scripts/progress_note.sh

subdialog-handoffs:
	python3 scripts/collect_subdialog_handoffs.py

ops-preflight:
	python3 scripts/ops_preflight.py

install-release-tool:
	python3 scripts/install_zhiku_release_tool.py

delegate-check:
	python3 scripts/local_agent_delegate.py --mode run --command check --task "本地检查并总结"

delegate-smoke:
	python3 scripts/local_agent_delegate.py --mode run --command smoke --task "线上冒烟并总结"

delegate-status:
	python3 scripts/local_agent_delegate.py --mode run --command status --task "云端状态并总结"
