import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from web.app import app

# Vercel serverless handler
if __name__ == '__main__':
    app.run()
