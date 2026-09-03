import os
from app import app

if __name__ == '__main__':
    # Wispbyte normally injects PORT. If it does not, the fallback can be
    # overridden in the startup command or environment settings.
    port = int(os.environ.get('PORT', '10346'))
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
