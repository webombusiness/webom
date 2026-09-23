# WebOM AI production Gunicorn configuration
# Provider calls are capped at 30s, while Gunicorn allows 60s so the
# application has enough time to fail over and return a response.
timeout = 60
graceful_timeout = 30
