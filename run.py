import os
from app import create_app
from app.config import mask_db_uri

app = create_app(os.environ.get('FLASK_ENV', 'development'))

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    backend = app.config.get('DB_BACKEND', 'unknown').upper()
    db_uri = mask_db_uri(app.config.get('SQLALCHEMY_DATABASE_URI'))
    print(f"[*] Database Backend: {backend} ({db_uri})")
    if app.config.get('DB_CONNECTION_WARNING'):
        print(f"[!] Database Warning: {app.config['DB_CONNECTION_WARNING']}")
    print(f"[*] Starting Community Parking System on http://127.0.0.1:{port}")
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False, threaded=True)
