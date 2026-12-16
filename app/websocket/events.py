"""
This material is based upon work supported by the United States Air Force under contract number FA8750-24-S-B079 (Prime Contractor Smart Information Flow Technologies (SIFT)).  Any opinions, findings and conclusions or recommendations expressed in this material are those of the author(s) and do not necessarily reflect the views of the United States Air Force.
 Copyright (c) 2026 RTX BBN Technologies. Licensed to US Government with unlimited rights.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
This is distributed in the hope that it will be useful, but without any warranty, without even the implied warranty of merchantability or fitness for a particular purpose.  See the GNU General Public License for more details. https://www.gnu.org/licenses/

WebSocket event handlers
"""
import logging
from datetime import datetime, timezone
from flask import request
from flask_socketio import emit

from app.auth import TooManyAttempts, _on_sessions_ended, authenticate_request, is_default_password

logger = logging.getLogger(__name__)


def register_handlers(socketio):
    """Register WebSocket event handlers"""
    connected = set()

    def drop_all():
        """Sign-ins were cancelled: close the live connections that used them."""
        for sid in list(connected):
            socketio.server.disconnect(sid)

    _on_sessions_ended.append(drop_all)
    
    @socketio.on('connect')
    def handle_connect():
        """Handle WebSocket connection. Returning False refuses it."""
        try:
            allowed = authenticate_request()
        except TooManyAttempts:
            allowed = None
        if not allowed or is_default_password():
            return False
        connected.add(request.sid)
        logger.info("WebSocket client connected")
        emit('message', {'type': 'connected', 'data': {'timestamp': datetime.now(timezone.utc).isoformat()}})

    @socketio.on('disconnect')
    def handle_disconnect():
        """Handle WebSocket disconnection"""
        connected.discard(request.sid)
        logger.info("WebSocket client disconnected")
