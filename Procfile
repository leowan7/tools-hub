release: flask --app app:app indexnow:ping || true
web: gunicorn app:app --bind 0.0.0.0:$PORT --preload
