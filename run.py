"""Development entry point:  python run.py   (use a WSGI server such as waitress/gunicorn in production)."""

import os

from pccms import create_app

app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 5000)),
        debug=bool(os.environ.get("PCCMS_DEBUG")),
    )
