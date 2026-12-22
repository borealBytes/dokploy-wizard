-- ADR 0042 — the hybrid desktop for the Codespaces kiosk.
--
-- HYPRLAND 0.57.2 PARSES CONFIG FILES WITH THE LUA LEXER (measured: the old
-- hyprlang syntax dies with "unexpected symbol near '#'" / "malformed number
-- near '1920x'"). The conversion of legacy files happens in start-hyprland,
-- which desktop logins use; the lane launches the compositor directly (no
-- systemd, no display manager), so the config is written in the native Lua
-- DSL (hl.* API, see example/hyprland.lua at the pinned tag).
--
-- Human input arrives through wayvnc as real seat input; the agent
-- (hypruse) arrives through Hyprland's socket.

-- Measured output name: Virtual-1, vkms' own connector. wayvnc's -o is read
-- from `hyprctl monitors` regardless, so this line only fixes the mode.
hl.monitor({
    output   = "Virtual-1",
    mode     = "1920x1080@60",
    position = "auto",
    scale    = "auto",
})

hl.config({
    -- no GPU: software GL everywhere (llvmpipe via the boot env); the kiosk
    -- is one fullscreen window and nothing needs to animate or blur
    general = {
        gaps_in  = 0,
        gaps_out = 0,
        layout   = "dwindle",
    },
    decoration = {
        rounding = 0,
        blur     = { enabled = false },
    },
    input = {
        -- no physical mouse exists; wayvnc injects cursor events as the seat
        kb_layout    = "us",
        follow_mouse = 1,
    },
})

-- NO autostart/exec here (measured): X variables are useless on this seat
-- (Xwayland is lazy and untriggered; the browsers run Wayland-native via
-- ozone). The boot chain starts the daemon and the kiosk itself, and the
-- handoff file /tmp/hypr-xenv is written by boot.sh with the signature
-- Hyprland minted for itself (a preset HYPRLAND_INSTANCE_SIGNATURE is
-- ignored at this version).

-- rung-4 panic escape hatch (hypruse docs): a human inside noVNC can kill
-- the compositor when the screen is fully wedged
hl.bind("SUPER + SHIFT + BACKSPACE", hl.dsp.exit())
