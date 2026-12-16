"""
This material is based upon work supported by the United States Air Force under contract number FA8750-24-S-B079 (Prime Contractor Smart Information Flow Technologies (SIFT)).  Any opinions, findings and conclusions or recommendations expressed in this material are those of the author(s) and do not necessarily reflect the views of the United States Air Force.
 Copyright (c) 2026 RTX BBN Technologies. Licensed to US Government with unlimited rights.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
This is distributed in the hope that it will be useful, but without any warranty, without even the implied warranty of merchantability or fitness for a particular purpose.  See the GNU General Public License for more details. https://www.gnu.org/licenses/

Flask application factory
"""
import os
import logging
from logging.handlers import RotatingFileHandler
from flask import Flask, send_from_directory, redirect, url_for, request, jsonify
from flask_cors import CORS
from flask_socketio import SocketIO

# Import configuration and state
from app.config import SECRET_KEY, PORT, CORS_ORIGINS, LOG_LEVEL, LOGS_DIR, LOG_MAX_BYTES, LOG_BACKUP_COUNT

# Import blueprints
from app.api import health_bp, streams_bp, recordings_bp, settings_bp, utils_bp, test_bp, hls_bp, auth_bp, tls_bp

# Import websocket handlers
from app.websocket import set_socketio, register_handlers

from app.utils.names import valid_feed_name, valid_file_name

# Import auth module
from app.auth import protect_secret_files, init_auth, auth_required, authenticate_request, is_default_password, key_may_use


def create_app():
    """
    Create and configure the Flask application
    """
    # Get absolute paths for static and template folders
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    static_folder = os.path.join(base_dir, 'web', 'static')
    template_folder = os.path.join(base_dir, 'web')
    
    # Initialize Flask app
    app = Flask(__name__, 
                static_folder=static_folder,
                static_url_path='/static',
                template_folder=template_folder)
    
    # Configure Flask
    app.config['SECRET_KEY'] = SECRET_KEY
    app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500MB max upload
    app.config['REMEMBER_COOKIE_DURATION'] = 86400 * 7      # 7 days
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['REMEMBER_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SECURE'] = True          # the site is HTTPS only
    app.config['REMEMBER_COOKIE_SECURE'] = True
    app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
    
    # Setup logging
    setup_logging()
    logger = logging.getLogger(__name__)
    logger.info("Starting TAK Video Restreamer")
    
    # Initialize authentication
    protect_secret_files()
    init_auth(app)

    # Initialize rate limiter
    try:
        from flask_limiter import Limiter
        from flask_limiter.util import get_remote_address
        limiter = Limiter(
            get_remote_address,
            app=app,
            default_limits=[],  # No global limit, applied per-route
            storage_uri="memory://",
        )
        app.limiter = limiter
        logger.info("Rate limiter initialized")
    except ImportError:
        logger.warning("Flask-Limiter not installed — rate limiting disabled")
        app.limiter = None
    
    # Which other web sites may call the API from a browser. None by default; public
    # video (/hls/ and /api/hls/proxy/) adds its own headers so it can be embedded.
    if not CORS_ORIGINS:
        socketio_origins = None      # same address as the page only
    elif CORS_ORIGINS == '*':
        socketio_origins = '*'
        logger.warning("⚠️  CORS is allowing ALL origins (*) - This is insecure for production!")
        logger.warning("⚠️  Set CORS_ORIGINS environment variable to restrict access")
        CORS(app, resources={r"/api/*": {"origins": "*"}})
    else:
        allowed_origins = [origin.strip() for origin in CORS_ORIGINS.split(',') if origin.strip()]
        socketio_origins = allowed_origins
        logger.info(f"CORS restricted to origins: {allowed_origins}")
        CORS(app, resources={r"/api/*": {"origins": allowed_origins}})
    
    # Initialize SocketIO
    # async_mode='eventlet' matches the Gunicorn --worker-class eventlet deployment.
    # In direct socketio.run() (dev mode) eventlet is also used, staying consistent.
    # On Python 3.13+, eventlet is incompatible; set SOCKETIO_ASYNC_MODE=threading to override.
    socketio_async_mode = os.environ.get('SOCKETIO_ASYNC_MODE', 'eventlet')
    socketio = SocketIO(app,
                       cors_allowed_origins=socketio_origins,
                       async_mode=socketio_async_mode,
                       ping_timeout=60,
                       ping_interval=25)
    
    # Inject SocketIO into broadcast module
    set_socketio(socketio)
    
    # Register WebSocket event handlers
    register_handlers(socketio)
    
    # Register blueprints
    app.register_blueprint(health_bp)
    from app.api.source import source_bp
    app.register_blueprint(source_bp)
    app.register_blueprint(streams_bp)
    app.register_blueprint(recordings_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(utils_bp)
    app.register_blueprint(test_bp)
    app.register_blueprint(hls_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(tls_bp)
    from app.api.feeds import feeds_bp
    app.register_blueprint(feeds_bp)
    from app.api.system import system_bp
    app.register_blueprint(system_bp)
    from app.api.telemetry import telemetry_bp
    app.register_blueprint(telemetry_bp)
    from app.api.outputs import outputs_bp
    app.register_blueprint(outputs_bp)
    from app.api.vpn import vpn_bp
    app.register_blueprint(vpn_bp)

    # Overall limit on the login endpoint. Wrong passwords have their own, stricter
    # limit (app.auth.guarded). The limit only works through the returned function.
    if app.limiter:
        login_view = app.view_functions.get('auth.login')
        if login_view:
            app.view_functions['auth.login'] = app.limiter.limit("20 per minute")(login_view)

    @app.errorhandler(429)
    def _too_many(e):
        return jsonify({'error': 'Too many attempts. Wait a minute and try again.'}), 429

    # Protect ALL API routes except public ones (health, auth login/status, HLS segments)
    _PUBLIC_PREFIXES = ('/api/health', '/api/auth/login', '/api/auth/status',
                        '/login', '/static/', '/hls/', '/api/hls/proxy/')
    _PAGES = ('/', '/recordings', '/settings', '/utils', '/test', '/videowall', '/vpn', '/cot')
    # All that works while the admin password is still the default one
    _WITH_DEFAULT_PASSWORD = ('/api/auth/me', '/api/auth/password', '/api/auth/logout', '/api/system/info')

    @app.before_request
    def _enforce_auth():
        path = request.path
        # Allow public paths
        for prefix in _PUBLIC_PREFIXES:
            if path.startswith(prefix):
                return None
        # Protect /api/* and page routes
        if not (path.startswith('/api/') or path in _PAGES):
            return None
        how = authenticate_request()
        if not how:
            if path.startswith('/api/'):
                return jsonify({'error': 'Authentication required'}), 401
            return redirect(url_for('login_page'))
        if path.startswith('/api/'):
            if is_default_password() and path not in _WITH_DEFAULT_PASSWORD:
                return jsonify({'error': 'Choose a new admin password first. Open the web page to do that.',
                                'password_change_required': True}), 403
            if how == 'key' and not key_may_use(request.method, path):
                return jsonify({'error': 'An API key cannot do this. Sign in with the admin password.'}), 403
        return None

    @app.before_request
    def _check_names():
        """Feed and file names from the address are safe before any code uses them."""
        args = request.view_args or {}
        for key in ('stream_name', 'stream'):
            if key in args and not valid_feed_name(args[key]):
                return jsonify({'error': 'Invalid feed name'}), 400
        if (request.blueprint == 'recordings' and 'filename' in args
                and not valid_file_name(args['filename'])):
            return jsonify({'error': 'Invalid file name'}), 400
        return None

    # Only these sites may show the pages in a frame (the /hls/FEED/player page: any site)
    frames = "'self'" if CORS_ORIGINS != '*' else '*'
    if CORS_ORIGINS and CORS_ORIGINS != '*':
        frames += ' ' + ' '.join(allowed_origins)
    page_policy = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                   "img-src 'self' data: blob: https://*.google.com; media-src 'self' blob:; worker-src 'self' blob:; "
                   "font-src 'self' data:; object-src 'none'; base-uri 'self'; form-action 'self'")

    @app.after_request
    def _browser_protection(resp):
        resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
        resp.headers.setdefault('Referrer-Policy', 'same-origin')
        if resp.mimetype == 'text/html':
            public_player = request.path.startswith('/hls/') and request.path.endswith('/player')
            resp.headers.setdefault('Content-Security-Policy',
                                    page_policy if public_player else f'{page_policy}; frame-ancestors {frames}')
            if not public_player and frames == "'self'":
                resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        return resp

    # Static file routes (protected by auth)
    @app.route('/login')
    def login_page():
        return send_from_directory(static_folder, 'login.html')

    @app.route('/')
    @auth_required
    def index():
        return send_from_directory(static_folder, 'index.html')
    
    @app.route('/recordings')
    @auth_required
    def recordings_page():
        return send_from_directory(static_folder, 'recordings.html')
    
    @app.route('/settings')
    @auth_required
    def settings_page():
        return send_from_directory(static_folder, 'settings.html')
    
    @app.route('/utils')
    @auth_required
    def utils_page():
        return send_from_directory(static_folder, 'utils.html')
    
    @app.route('/test')
    @auth_required
    def test_page():
        return send_from_directory(static_folder, 'test_video_input.html')
    
    @app.route('/videowall')
    @auth_required
    def videowall_page():
        return send_from_directory(static_folder, 'videowall.html')

    @app.route('/vpn')
    @auth_required
    def vpn_page():
        return send_from_directory(static_folder, 'vpn.html')

    @app.route('/cot')
    @auth_required
    def cot_page():
        return send_from_directory(static_folder, 'cot.html')

    logger.info(f"Flask app initialized with {len(app.blueprints)} blueprints")
    
    # Store socketio instance on app for access in main
    app.socketio = socketio

    # Restore ABR state from previous run (streams that had ABR enabled)
    from app.services.abr import abr_manager as _abr
    _abr.restore_state()
    
    return app


def setup_logging():
    """Configure application logging with rotation"""
    os.makedirs(LOGS_DIR, exist_ok=True)
    
    # Create rotating file handler
    log_file = os.path.join(LOGS_DIR, 'app.log')
    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT
    )
    file_handler.setFormatter(logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    ))
    
    # Configure root logger
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL),
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logging.StreamHandler(),  # Console output
            file_handler  # Rotating file output
        ]
    )
    
    # Set specific loggers to WARNING to reduce noise
    logging.getLogger('werkzeug').setLevel(logging.WARNING)
    logging.getLogger('engineio').setLevel(logging.WARNING)
    logging.getLogger('socketio').setLevel(logging.WARNING)
