## Summary

<!-- What does this PR change, and why? Link the issue it closes (e.g. "Closes #123"). -->

## Type of change

- [ ] Bug fix
- [ ] New feature / indicator / data-source adapter
- [ ] Refactor (no behaviour change)
- [ ] Documentation / tooling

## How was it tested?

- [ ] `cd backend && python -m pytest -x --tb=short -q`
- [ ] `cd frontend && npx tsc --noEmit && npx vitest run && npm run build`
- [ ] Manually checked in the browser (describe below, screenshots welcome)

## Checklist

- [ ] No secrets, API keys, personal paths, market data files or `.env` content in the diff
- [ ] New settings are added to `.env.example` with an English comment and a safe placeholder
- [ ] Tests added or updated; tests never call a real paid API or require real `data/`
- [ ] Docs / README updated if behaviour or configuration changed
