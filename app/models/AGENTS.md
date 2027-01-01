# Models rules
Repository and `app/` rules also apply. These are Pydantic request and response models plus the password and
token hashing in `users.py`; they import from `utils` only.
- Request models reject unknown fields (`extra="forbid"`), so a stale client fails visibly. Keep that for
  new request models.
- Limits and defaults come from `app/utils/constants.py`. Do not repeat a literal that the UI or `db` also uses.
- Response models such as `UserPublic` never carry password hashes, tokens or recipient secrets.
  Add a field to a public model only after checking that it holds no credential.
- `users.py`: `hash_password`, `verify_password`, `new_token` and `hash_token` are the only hashing path.
  Do not lower the iteration count or add a second scheme; stored hashes must keep verifying.
- Normalize user names through `normalize_username`, not in callers.
- A validation change alters the API contract: trace the routers in `api/` and the stored data in `db/`.
- Checks: `tests/test_models_and_settings.py` plus the `tests/test_api_*.py` module of the affected router,
  run through `tools/run-limited.sh`.
