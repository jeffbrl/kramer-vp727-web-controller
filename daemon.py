"""FastAPI web daemon for the Kramer VP-727 Web Controller.

Implements REST API endpoints, WebSocket server for state updates, and serves
the SPA frontend.
"""

from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
import uvicorn
import yaml
from config import AppConfig, load_config, InputConfig
from connection import ScalerConnection

# Set up logging format and levels
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("kramer.daemon")

# Load configuration settings
config_file = Path("config.yaml")
try:
    config: AppConfig = load_config(config_file)
except Exception as e:
    logger.critical("Failed to load configuration: %s", e)
    raise SystemExit(1)

# Instantiate the shared connection manager
scaler_conn = ScalerConnection(config)


class WebSocketManager:
    """Manages active WebSocket connections for real-time state broadcast."""

    def __init__(self) -> None:
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket) -> None:
        """Accept a new WebSocket connection and store it."""
        await websocket.accept()
        self.active_connections.append(websocket)
        # Push initial status update
        try:
            await websocket.send_json(self.get_status_payload())
        except Exception:
            self.disconnect(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        """Remove a closed WebSocket connection."""
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast_state(self) -> None:
        """Broadcast the current scaler state to all connected clients."""
        payload = self.get_status_payload()
        for connection in list(self.active_connections):
            try:
                await connection.send_json(payload)
            except Exception:
                self.disconnect(connection)

    def get_status_payload(self) -> dict:
        """Format the current status as a serializable dictionary."""
        return {
            "status": scaler_conn.status,
            "hardware": {
                "ip": config.hardware.scaler_ip,
                "port": config.hardware.scaler_port,
                "firmware_generation": scaler_conn.firmware_generation,
            },
            "state": {
                "program_source": scaler_conn.program_source,
                "preview_source": scaler_conn.preview_source,
                "panel_locked": scaler_conn.panel_locked,
                "program_input_type": scaler_conn.program_input_type,
                "preview_input_type": scaler_conn.preview_input_type,
                "program_resolution": scaler_conn.program_resolution,
                "preview_resolution": scaler_conn.preview_resolution,
                "program_aspect_ratio": scaler_conn.program_aspect_ratio,
                "preview_aspect_ratio": scaler_conn.preview_aspect_ratio,
                "program_contrast": scaler_conn.program_contrast,
                "preview_contrast": scaler_conn.preview_contrast,
                "program_brightness": scaler_conn.program_brightness,
                "preview_brightness": scaler_conn.preview_brightness,
                "program_saturation": scaler_conn.program_saturation,
                "preview_saturation": scaler_conn.preview_saturation,
                "program_tint": scaler_conn.program_tint,
                "preview_tint": scaler_conn.preview_tint,
                "program_sharpness": scaler_conn.program_sharpness,
                "preview_sharpness": scaler_conn.preview_sharpness,
                "program_h_position": scaler_conn.program_h_position,
                "preview_h_position": scaler_conn.preview_h_position,
                "program_v_position": scaler_conn.program_v_position,
                "preview_v_position": scaler_conn.preview_v_position,
                "program_zoom_ratio": scaler_conn.program_zoom_ratio,
                "preview_zoom_ratio": scaler_conn.preview_zoom_ratio,
                "program_zoom_h_pan": scaler_conn.program_zoom_h_pan,
                "preview_zoom_h_pan": scaler_conn.preview_zoom_h_pan,
                "program_zoom_v_pan": scaler_conn.program_zoom_v_pan,
                "preview_zoom_v_pan": scaler_conn.preview_zoom_v_pan,
            },
            "config": {
                "matrix": {
                    "inputs": {
                        str(k): v.model_dump() for k, v in config.matrix.inputs.items()
                    },
                    "outputs": {str(k): v for k, v in config.matrix.outputs.items()},
                },
                "custom_resolutions": {
                    "active_profile": config.custom_resolutions.active_profile,
                    "profiles": {
                        k: v.model_dump()
                        for k, v in config.custom_resolutions.profiles.items()
                    },
                },
            },
        }


ws_manager = WebSocketManager()


async def on_scaler_state_changed() -> None:
    """Callback triggered by the connection manager when scaler state changes."""
    logger.debug("State update detected, broadcasting to WebSockets...")
    await ws_manager.broadcast_state()


# Register our callback
scaler_conn.subscribe(on_scaler_state_changed)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle context manager starting/stopping background tasks."""
    import anyio

    logger.info("Starting background scaler connection worker...")
    async with anyio.create_task_group() as tg:
        tg.start_soon(scaler_conn.run_loop)
        yield
        # On shutdown, task group cancellation closes connection automatically


app = FastAPI(
    title="Kramer VP-727 Web Controller",
    description="REST & WebSocket API Bridge for the Kramer VP-727 presentation scaler.",
    version="1.0.0",
    lifespan=lifespan,
)


# API Models
class RouteRequest(BaseModel):
    """API model for routing a matrix input to a destination bus."""

    source_input: int = Field(
        ...,
        ge=1,
        le=8,
        description="Physical input channel source (1-8)",
        examples=[3],
    )
    destination_bus: Literal["program", "preview"] = Field(
        ...,
        description="Target destination bus",
        examples=["preview"],
    )


class CustomResolutionRequest(BaseModel):
    """API model for writing custom resolution parameters."""

    htotal: int = Field(..., description="Horizontal Total pixels")
    hactive: int = Field(..., description="Horizontal Active pixels")
    hsync: int = Field(..., description="Horizontal Sync duration")
    hstart: int = Field(..., description="Horizontal Start position")
    vtotal: int = Field(..., description="Vertical Total lines")
    vactive: int = Field(..., description="Vertical Active lines")
    vsync: int = Field(..., description="Vertical Sync duration")
    vstart: int = Field(..., description="Vertical Start position")
    hpolarity: int = Field(0, description="Horizontal polarity (0: -, 1: +)")
    vpolarity: int = Field(1, description="Vertical polarity (0: -, 1: +)")
    oclk: int | None = Field(None, description="Output clock (6-200 MHz)")
    delay: int = Field(0, description="Delay (0-255)")


class OsdRequest(BaseModel):
    """API model for setting the OSD menu display state."""

    state: bool = Field(
        ...,
        description="OSD display state (true to display OSD, false to hide it)",
        examples=[True],
    )


class OutputResolutionRequest(BaseModel):
    """API model for setting the output resolution on Preview or Program bus."""

    bus: Literal["program", "preview"] = Field(
        ...,
        description="Target destination bus",
        examples=["preview"],
    )
    resolution_id: int = Field(
        ...,
        ge=0,
        le=17,
        description="Resolution ID mapping (0 to 17)",
        examples=[16],
    )


class InputTypeRequest(BaseModel):
    """API model for setting the input signal type of a bus (Program or Preview)."""

    bus: Literal["program", "preview"] = Field(
        ...,
        description="Target destination bus",
        examples=["preview"],
    )
    type_id: int = Field(
        ...,
        ge=0,
        le=8,
        description="Input signal type ID (0=RGBHV, 1=RGBS(PC), 2=RGsB(PC), 3=HD Component, 4=SD Component, 5=RGBS(Video), 6=RGsB(Video), 7=Y/C, 8=Video)",
        examples=[8],
    )


class AspectRatioRequest(BaseModel):
    """API model for setting the scale aspect ratio of a bus (Program or Preview)."""

    bus: Literal["program", "preview"] = Field(
        ...,
        description="Target destination bus",
        examples=["preview"],
    )
    aspect_ratio_id: int = Field(
        ...,
        ge=0,
        le=5,
        description="Aspect ratio ID (0=Anamorphic, 1=Virtual Wide, 2=Letterbox, 3=Native, 4=4:3 Output, 5=User Define)",
        examples=[4],
    )


class PictureAdjustmentRequest(BaseModel):
    """API model for setting a picture adjustment (contrast, brightness, saturation, tint, sharpness)."""

    bus: Literal["program", "preview"] = Field(
        ...,
        description="Target destination bus",
        examples=["preview"],
    )
    parameter: Literal[
        "contrast",
        "brightness",
        "saturation",
        "tint",
        "sharpness",
        "h_position",
        "v_position",
        "zoom_ratio",
        "zoom_h_pan",
        "zoom_v_pan",
    ] = Field(
        ...,
        description="Picture parameter to adjust",
        examples=["contrast"],
    )
    value: int = Field(
        ...,
        description="Value to set the parameter to (-32 to 64 depending on parameter)",
        examples=[0],
    )


class HardwareConfigSettings(BaseModel):
    """API model for scaler hardware IP and port configuration settings."""

    scaler_ip: str = Field(..., description="IP address of the physical scaler")
    scaler_port: int = Field(5000, description="TCP port of the physical scaler")


class SaveConfigRequest(BaseModel):
    """API model for updating overall configuration."""

    hardware: HardwareConfigSettings
    inputs: dict[int, InputConfig]


@app.get("/api/v1/status")
async def get_status() -> dict:
    """Fetch connection status, cached firmware generation, and state configurations."""
    return ws_manager.get_status_payload()


@app.post("/api/v1/route", status_code=202)
async def route_channel(payload: RouteRequest) -> dict:
    """Route input channel to specified destination bus (program or preview)."""
    ch_val = payload.source_input - 1
    cmd_id = 94 if payload.destination_bus == "program" else 42
    cmd = f"Y 0 {cmd_id} {ch_val}"

    try:
        await scaler_conn.send_command(cmd)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to write route command: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"command_sent": cmd, "status": "acknowledged"}


@app.post("/api/v1/transition")
async def execute_transition() -> dict:
    """Trigger an immediate TAKE transition, swapping preview onto program."""
    cmd = "Y 0 16 3 1"

    try:
        await scaler_conn.send_command(cmd)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to write transition command: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"action": "TAKE", "status": "success"}


@app.post("/api/v1/resolution/custom")
async def write_custom_resolution(payload: CustomResolutionRequest) -> dict:
    """Write custom geometric layout timing parameters down to non-volatile memory."""
    import anyio

    # Save original resolutions so we can preserve Program and Preview independence
    orig_prog_res = scaler_conn.program_resolution if scaler_conn.program_resolution is not None else 17
    orig_prev_res = scaler_conn.preview_resolution if scaler_conn.preview_resolution is not None else 17

    # Save original input signal types so we can restore them (resolution changes auto-detect/reset them)
    orig_prog_input_type = scaler_conn.program_input_type
    orig_prev_input_type = scaler_conn.preview_input_type

    # 1. Determine dynamic base resolution and standard timing parameters
    # We use custom standard VESA widescreen timings directly for optimal 1:1 mapping on widescreen monitors.
    if payload.vactive == 1050:
        # Native WSXGA+ (1680x1050 @ 60Hz)
        base_res_id = 10  # 1400x1050
        vt_actual = 1089
        ht_actual = 2240
        hsync_actual = 176
        hstart_actual = 456  # 176 + 280
        vsync_actual = 6
        vstart_actual = 36   # 6 + 30
        hpolarity_actual = 0
        vpolarity_actual = 1
        oclk_int = 146
        oclk_frac = 250
    elif payload.vactive == 800:
        # Standard VESA WXGA (1280x800 @ 60Hz)
        base_res_id = 6   # 1280x768 (widescreen baseline)
        vt_actual = 831
        ht_actual = 1680
        hsync_actual = 128
        hstart_actual = 328  # 128 + 200 (hstart from config.yaml is 200)
        vsync_actual = 6
        vstart_actual = 28   # 6 + 22 (vstart from config.yaml is 22)
        hpolarity_actual = 0
        vpolarity_actual = 1
        oclk_int = 83
        oclk_frac = 500
    elif payload.vactive == 640:
        # Standard VESA WXGA (1024x640 @ 60Hz)
        base_res_id = 4   # 1024x768 baseline
        vt_actual = 665
        ht_actual = 1312
        hsync_actual = 96
        hstart_actual = 240  # 96 + 144 (hstart from config.yaml is 144)
        vsync_actual = 6
        vstart_actual = 22   # 6 + 16 (vstart from config.yaml is 16)
        hpolarity_actual = 0
        vpolarity_actual = 1
        oclk_int = 52
        oclk_frac = 350
    else:
        # Fallback to standard VESA baseline logic for other custom resolutions
        if payload.vactive <= 480:
            base_res_id = 0   # 640x480
            std_vt = 525
        elif payload.vactive <= 600:
            base_res_id = 1   # 800x600
            std_vt = 628
        elif payload.vactive <= 768:
            base_res_id = 4   # 1024x768
            std_vt = 806
        elif payload.vactive <= 1024:
            base_res_id = 7   # SXGA (1280x1024)
            std_vt = 1066
        elif payload.vactive <= 1050:
            base_res_id = 10  # 1400x1050
            std_vt = 1089
        else:
            base_res_id = 11  # UXGA (1600x1200)
            std_vt = 1250

        vt_actual = max(payload.vtotal, std_vt)
        ht_actual = payload.htotal
        hsync_actual = payload.hsync
        hstart_actual = payload.hsync + payload.hstart
        vsync_actual = payload.vsync
        vstart_actual = payload.vsync + payload.vstart
        hpolarity_actual = payload.hpolarity
        vpolarity_actual = payload.vpolarity

        oclk_int = payload.oclk
        oclk_frac = 0
        if oclk_int is None:
            # Standard CVT pixel clock calculation (HT * VT_actual * 60)
            calculated_clock = payload.htotal * vt_actual * 60 / 1_000_000
            oclk_int = int(calculated_clock)
            oclk_frac = int(round((calculated_clock - oclk_int) * 1000))
            # Clamp to valid hardware ranges
            oclk_int = max(6, min(200, oclk_int))
            oclk_frac = max(0, min(999, oclk_frac))

    # Construct the step-by-step commands to write timings safely to avoid math/boundary collisions
    # Step A: Temporary small active sizes
    temp_cmds = [
        "Y 0 136 640",  # Program HA = 640
        "Y 0 141 480",  # Program VA = 480
        "Y 0 84 640",   # Preview HA = 640
        "Y 0 89 480",   # Preview VA = 480
    ]

    # Step B: Write target total sizes
    total_cmds = [
        f"Y 0 133 {ht_actual}",  # Program HT
        f"Y 0 138 {vt_actual}",  # Program VT
        f"Y 0 81 {ht_actual}",   # Preview HT
        f"Y 0 86 {vt_actual}",   # Preview VT
    ]

    # Step C: Write remaining custom parameters
    param_cmds = [
        # Program (133 to 144)
        f"Y 0 134 {hsync_actual}",
        f"Y 0 135 {hstart_actual}",
        f"Y 0 136 {payload.hactive}",
        f"Y 0 137 {hpolarity_actual}",
        f"Y 0 139 {vsync_actual}",
        f"Y 0 140 {vstart_actual}",
        f"Y 0 141 {payload.vactive}",
        f"Y 0 142 {vpolarity_actual}",
        f"Y 0 143 {oclk_int} {oclk_frac}",
        f"Y 0 144 {payload.delay}",

        # Preview (81 to 92)
        f"Y 0 82 {hsync_actual}",
        f"Y 0 83 {hstart_actual}",
        f"Y 0 84 {payload.hactive}",
        f"Y 0 85 {hpolarity_actual}",
        f"Y 0 87 {vsync_actual}",
        f"Y 0 88 {vstart_actual}",
        f"Y 0 89 {payload.vactive}",
        f"Y 0 90 {vpolarity_actual}",
        f"Y 0 91 {oclk_int} {oclk_frac}",
        f"Y 0 92 {payload.delay}",
    ]

    try:
        # Step 0: Ensure output refresh rates are set to 60Hz (value 1)
        await scaler_conn.send_command("Y 0 131 1")
        await anyio.sleep(0.3)
        await scaler_conn.send_command("Y 0 79 1")
        await anyio.sleep(0.3)

        # Step 1: Temporarily set output resolution to the selected base resolution to open up vertical constraints
        await scaler_conn.send_command(f"Y 0 130 {base_res_id}")
        await anyio.sleep(0.5)
        await scaler_conn.send_command(f"Y 0 78 {base_res_id}")
        await anyio.sleep(1.0)

        # Step 2: Import the timing baselines into the custom User Mode slots
        await scaler_conn.send_command("Y 0 145")
        await anyio.sleep(0.5)
        await scaler_conn.send_command("Y 0 93")
        await anyio.sleep(1.0)

        # Step 3: Switch output resolutions to User define (index 17)
        await scaler_conn.send_command("Y 0 130 17")
        await anyio.sleep(0.5)
        await scaler_conn.send_command("Y 0 78 17")
        await anyio.sleep(1.5)

        # Step 4: Write all custom timing parameters sequentially with 0.3s sleep for EEPROM save cycles
        for cmd in temp_cmds + total_cmds + param_cmds:
            await scaler_conn.send_command(cmd)
            await anyio.sleep(0.3)

        # Step 5: Restore resolutions to their original selections if they were not User Define (17)
        # This keeps the Program and Preview output buses independent when syncing custom timings.
        if orig_prog_res != 17:
            await scaler_conn.send_command(f"Y 0 130 {orig_prog_res}")
            await anyio.sleep(0.5)
        if orig_prev_res != 17:
            await scaler_conn.send_command(f"Y 0 78 {orig_prev_res}")
            await anyio.sleep(0.5)

        # Step 6: Restore input signal types if they were reset during the resolution change sequence
        if orig_prog_input_type is not None:
            await scaler_conn.send_command(f"Y 0 95 {orig_prog_input_type}")
            await anyio.sleep(0.5)
        if orig_prev_input_type is not None:
            await scaler_conn.send_command(f"Y 0 43 {orig_prev_input_type}")
            await anyio.sleep(0.5)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to write custom resolution commands: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {
        "profile_written": "User-Def",
        "parameters": {"hactive": payload.hactive, "vactive": payload.vactive},
        "status": "synchronized",
    }


@app.post("/api/v1/osd")
async def toggle_osd(payload: OsdRequest) -> dict:
    """Toggle the On-Screen Display (OSD) menu state on the physical unit."""
    val = 1 if payload.state else 0
    cmd = f"Y 0 200 {val}"

    try:
        await scaler_conn.send_command(cmd)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to write OSD command: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"command_sent": cmd, "osd_state": "On" if payload.state else "Off"}


@app.post("/api/v1/resolution/output")
async def set_output_resolution(payload: OutputResolutionRequest) -> dict:
    """Set the active scaling output resolution for the Preview or Program bus."""
    cmd_id = 130 if payload.bus == "program" else 78
    cmd = f"Y 0 {cmd_id} {payload.resolution_id}"

    try:
        await scaler_conn.send_command(cmd)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to set output resolution: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {
        "command_sent": cmd,
        "bus": payload.bus,
        "resolution_id": payload.resolution_id,
    }


@app.post("/api/v1/input/type")
async def set_input_type(payload: InputTypeRequest) -> dict:
    """Set the input signal type for the currently routed channel on Program or Preview bus."""
    cmd_id = 95 if payload.bus == "program" else 43
    cmd = f"Y 0 {cmd_id} {payload.type_id}"

    try:
        await scaler_conn.send_command(cmd)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to write input type command: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {
        "command_sent": cmd,
        "bus": payload.bus,
        "type_id": payload.type_id,
        "status": "success",
    }


@app.post("/api/v1/aspect")
async def set_aspect_ratio(payload: AspectRatioRequest) -> dict:
    """Set the scale aspect ratio for the Program or Preview bus."""
    cmd_id = 117 if payload.bus == "program" else 65
    cmd = f"Y 0 {cmd_id} {payload.aspect_ratio_id}"

    try:
        await scaler_conn.send_command(cmd)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to write aspect ratio command: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {
        "command_sent": cmd,
        "bus": payload.bus,
        "aspect_ratio_id": payload.aspect_ratio_id,
        "status": "success",
    }


PICTURE_PARAMS = {
    "contrast": {"preview": 45, "program": 97, "min": -32, "max": 32},
    "brightness": {"preview": 46, "program": 98, "min": -32, "max": 32},
    "saturation": {"preview": 49, "program": 101, "min": -32, "max": 32},
    "tint": {"preview": 54, "program": 106, "min": -32, "max": 32},
    "sharpness": {"preview": 55, "program": 107, "min": -32, "max": 64},
    "h_position": {"preview": 47, "program": 99, "min": -50, "max": 50},
    "v_position": {"preview": 48, "program": 100, "min": -50, "max": 50},
    "zoom_ratio": {"preview": 62, "program": 114, "min": 0, "max": 10},
    "zoom_h_pan": {"preview": 63, "program": 115, "min": -64, "max": 64},
    "zoom_v_pan": {"preview": 64, "program": 116, "min": -64, "max": 64},
}


@app.post("/api/v1/picture")
async def set_picture_adjustment(payload: PictureAdjustmentRequest) -> dict:
    """Set picture adjustments (contrast, brightness, saturation, tint, sharpness) on a bus."""
    param_info = PICTURE_PARAMS.get(payload.parameter)
    if not param_info:
        raise HTTPException(
            status_code=400, detail=f"Unknown picture parameter: {payload.parameter}"
        )

    if not (param_info["min"] <= payload.value <= param_info["max"]):
        raise HTTPException(
            status_code=400,
            detail=f"Value for {payload.parameter} must be between {param_info['min']} and {param_info['max']}",
        )

    cmd_id = param_info[payload.bus]
    cmd = f"Y 0 {cmd_id} {payload.value}"

    try:
        await scaler_conn.send_command(cmd)
    except ConnectionError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("Failed to write picture adjustment command: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {
        "command_sent": cmd,
        "bus": payload.bus,
        "parameter": payload.parameter,
        "value": payload.value,
        "status": "success",
    }


@app.post("/api/v1/config")
async def save_config(payload: SaveConfigRequest) -> dict:
    """Save the customized connection settings and input labels/icons to config.yaml."""
    config.matrix.inputs = payload.inputs

    ip = payload.hardware.scaler_ip.strip()
    port = payload.hardware.scaler_port

    # Update the scaler connection settings and force reconnect if needed (this updates config in-place)
    await scaler_conn.update_scaler_settings(ip, port)

    try:
        config_data = config.model_dump()
        with open(config_file, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                config_data, f, default_flow_style=False, sort_keys=False
            )
        logger.info("Configuration successfully written to %s", config_file)
    except Exception as e:
        logger.exception("Failed to write configuration to %s: %s", config_file, e)
        raise HTTPException(
            status_code=500, detail="Failed to write configuration file"
        )


    # Broadcast new state/config immediately to all WebSockets
    await ws_manager.broadcast_state()

    return {"status": "success", "message": "Configuration saved successfully"}


@app.websocket("/api/v1/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """WebSocket endpoint to broadcast status updates in real-time."""
    await ws_manager.connect(websocket)
    try:
        while True:
            # Keep WebSocket connection alive and listen for any inbound text.
            # We don't process inbound WebSocket commands for now, only client keep-alive.
            await websocket.receive_text()
    except WebSocketDisconnect:
        logger.debug("WebSocket client disconnected.")
    finally:
        ws_manager.disconnect(websocket)


# Serve SPA UI Frontend
@app.get("/", response_class=HTMLResponse)
async def serve_index() -> HTMLResponse:
    """Serve the single-page application dashboard frontend."""
    static_index = Path("static/index.html")
    if not static_index.exists():
        raise HTTPException(
            status_code=404,
            detail="Frontend static template file not found.",
        )
    return HTMLResponse(content=static_index.read_text(encoding="utf-8"))


def run_daemon() -> None:
    """Start the uvicorn web server based on config.yaml specifications."""
    uvicorn.run(
        "daemon:app",
        host=config.server.host,
        port=config.server.port,
        reload=config.server.debug,
    )


if __name__ == "__main__":
    run_daemon()
