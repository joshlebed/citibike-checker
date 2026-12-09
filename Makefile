.PHONY: check deploy

check:            ## the pytest suite, then homelab's lint when that repo is a sibling
	uv run pytest tests/ -q
	@if [ -x ../homelab/scripts/check.sh ]; then ../homelab/scripts/check.sh "$(CURDIR)"; fi

deploy: check     ## there is no deploy command: a push to main ships it
	@echo "Pushing to main is the deploy: .github/workflows/deploy.yml runs pytest, then sam build && sam deploy,"
	@echo "and GitHub Pages serves docs/. Review, then: git push origin main && gh run watch"
