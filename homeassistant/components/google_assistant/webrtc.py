"""WebRTC signaling for streaming cameras to Google Assistant devices."""

from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
import logging
import secrets

from aiohttp import web

from homeassistant.components import camera
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.http import KEY_HASS, HomeAssistantView
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.ulid import secure_ulid_now

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

SIGNALING_URL = "/api/google_assistant/camera_stream/{token}"

# Google doesn't support trickle ICE, so the answer must include all candidates.
# Providers like go2rtc and Matter never signal the end of gathering, so this
# timeout delays every stream, but relay candidates can take a few seconds.
RTC_ANSWER_TIMEOUT = 10
RTC_CANDIDATE_GATHERING_TIMEOUT = 5

SIGNALING_TIMEOUT = 60
RTC_MAX_SESSION_DURATION = 3600


@dataclass
class _SignalingSession:
    """A camera stream requested by Google, identified by its signaling token."""

    entity_id: str
    cancel_expiry: CALLBACK_TYPE
    close_camera_session: CALLBACK_TYPE | None = None


DATA_SIGNALING_SESSIONS: HassKey[dict[str, _SignalingSession]] = HassKey(
    f"{DOMAIN}_camera_signaling_sessions"
)


@callback
def async_create_signaling_path(hass: HomeAssistant, entity_id: str) -> str:
    """Create a signaling session for a camera and return its URL path."""
    if (sessions := hass.data.get(DATA_SIGNALING_SESSIONS)) is None:
        sessions = hass.data[DATA_SIGNALING_SESSIONS] = {}
        hass.http.register_view(CameraStreamSignalingView())

    token = secrets.token_urlsafe()
    sessions[token] = _SignalingSession(
        entity_id, _async_schedule_expiry(hass, token, SIGNALING_TIMEOUT)
    )
    return SIGNALING_URL.format(token=token)


@callback
def _async_schedule_expiry(
    hass: HomeAssistant, token: str, delay: float
) -> CALLBACK_TYPE:
    """Close the signaling session after a delay."""

    @callback
    def _expire(_now: object) -> None:
        _LOGGER.debug("Signaling session for %s expired", token)
        _async_close_session(hass, token)

    return async_call_later(hass, delay, _expire)


@callback
def _async_close_session(hass: HomeAssistant, token: str) -> None:
    """Close a signaling session and its camera WebRTC session."""
    if (session := hass.data[DATA_SIGNALING_SESSIONS].pop(token, None)) is None:
        return
    session.cancel_expiry()
    if session.close_camera_session is not None:
        session.close_camera_session()


async def _async_get_webrtc_answer(
    hass: HomeAssistant, camera_entity: camera.Camera, offer: str, session_id: str
) -> str:
    """Negotiate a WebRTC session and return an SDP answer with all candidates.

    The camera session is closed and HomeAssistantError raised on failure.
    """
    answer = await camera.async_get_complete_webrtc_answer(
        hass,
        camera_entity,
        offer,
        session_id,
        answer_timeout=RTC_ANSWER_TIMEOUT,
        gathering_timeout=RTC_CANDIDATE_GATHERING_TIMEOUT,
    )
    answer_candidates = [
        line.removeprefix("a=")
        for line in answer.split("\r\n")
        if line.startswith("a=candidate:")
    ]
    if not answer_candidates:
        camera_entity.close_webrtc_session(session_id)
        raise HomeAssistantError(
            "Failed to negotiate WebRTC session: no ICE candidates available"
        )
    _LOGGER.debug(
        "WebRTC answer for session %s includes ICE candidates: %s",
        session_id,
        answer_candidates,
    )
    return answer


class CameraStreamSignalingView(HomeAssistantView):
    """Exchange the WebRTC offer and answer with a Google device.

    The token in the URL authenticates the request, like the HLS stream URLs.
    """

    url = SIGNALING_URL
    name = "api:google_assistant:camera_stream"
    requires_auth = False
    # Cast receivers send the request from https://www.gstatic.com
    cors_allowed = True

    async def post(self, request: web.Request, token: str) -> web.Response:
        """Handle a signaling message."""
        hass = request.app[KEY_HASS]
        try:
            data = await request.json()
        except ValueError:
            return self.json_message("Invalid JSON", HTTPStatus.BAD_REQUEST)

        # Looked up after reading the body, as the session can end meanwhile
        if (session := hass.data[DATA_SIGNALING_SESSIONS].get(token)) is None:
            return self.json_message("Unknown session", HTTPStatus.NOT_FOUND)

        match data:
            case {"action": "offer", "sdp": str() as offer}:
                return await self._async_handle_offer(hass, token, session, offer)
            case {"action": "end"}:
                _LOGGER.debug("Google ended the stream of %s", session.entity_id)
                _async_close_session(hass, token)
                return self.json({})

        return self.json_message("Unsupported message", HTTPStatus.BAD_REQUEST)

    async def _async_handle_offer(
        self,
        hass: HomeAssistant,
        token: str,
        session: _SignalingSession,
        offer: str,
    ) -> web.Response:
        """Negotiate the camera WebRTC session and return the answer."""
        if session.close_camera_session is not None:
            return self.json_message("Session already started", HTTPStatus.BAD_REQUEST)

        try:
            camera_entity = camera.get_camera_from_entity_id(hass, session.entity_id)
        except HomeAssistantError as err:
            _async_close_session(hass, token)
            return self.json_message(str(err), HTTPStatus.NOT_FOUND)

        session_id = secure_ulid_now()
        session.close_camera_session = partial(
            camera_entity.close_webrtc_session, session_id
        )
        session.cancel_expiry()
        session.cancel_expiry = _async_schedule_expiry(
            hass, token, RTC_MAX_SESSION_DURATION
        )
        _LOGGER.debug(
            "Starting WebRTC session %s for %s", session_id, session.entity_id
        )

        try:
            answer = await _async_get_webrtc_answer(
                hass, camera_entity, offer, session_id
            )
        except HomeAssistantError as err:
            _LOGGER.debug("WebRTC session %s failed: %s", session_id, err)
            # The camera session is already closed
            session.close_camera_session = None
            _async_close_session(hass, token)
            return self.json_message(str(err), HTTPStatus.INTERNAL_SERVER_ERROR)
        except BaseException:
            # E.g. Google closed the request, which cancels the handler
            if hass.data[DATA_SIGNALING_SESSIONS].get(token) is session:
                _async_close_session(hass, token)
            else:
                # Ended during negotiation, before the provider may have
                # registered the session to close
                camera_entity.close_webrtc_session(session_id)
            raise

        if hass.data[DATA_SIGNALING_SESSIONS].get(token) is not session:
            # Ended or expired during negotiation, before the provider may
            # have registered the session to close
            camera_entity.close_webrtc_session(session_id)
            return self.json_message("Session ended", HTTPStatus.NOT_FOUND)

        return self.json({"action": "answer", "sdp": answer})
