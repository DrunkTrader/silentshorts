# ops/

`check_app_refs.py` fails when code reaches a name through the app module that
`app.py` no longer has. Run it after moving or deleting anything in `app.py`
(`tests/test_app_refs.py` runs it too):

```bash
python ops/check_app_refs.py
```
