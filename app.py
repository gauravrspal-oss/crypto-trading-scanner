"""Flask application factory and WSGI entry point."""
import os
import time

from flask import Flask, jsonify, render_template

from scanner import Scanner


def create_app(scanner_service=None):
    """Create the web app, optionally injecting a scanner for isolated tests."""
    service = scanner_service if scanner_service is not None else Scanner()
    application = Flask(__name__)

    @application.after_request
    def no_cache(response):
        response.headers['Cache-Control'] = 'no-store, max-age=0'
        return response

    @application.get('/api/scan')
    @application.get('/api/status')
    def scan():
        service.touch()
        return jsonify(service.result(time.time()))

    @application.get('/')
    def home():
        return render_template('index.html')

    return application


app = create_app()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)))
