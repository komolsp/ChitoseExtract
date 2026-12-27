use gpui_kit::{App, Bounds, DisplayId, Pixels, Window, WindowBounds, point, px, size};
use serde::{Deserialize, Serialize};
use std::{fs, path::PathBuf};

#[derive(Deserialize, Serialize)]
struct Placement {
    x: f32,
    y: f32,
    width: f32,
    height: f32,
    display_id: Option<u64>,
    display_uuid: Option<String>,
    maximized: bool,
    fullscreen: bool,
}

fn path() -> Option<PathBuf> {
    Some(crate::profile_root()?.join("window.json"))
}

pub fn save(window: &Window, cx: &App) {
    let Some(path) = path() else {
        return;
    };
    let state = window.window_bounds();
    let bounds = state.get_bounds();
    let display = window.display(cx);
    let placement = Placement {
        x: bounds.origin.x.into(),
        y: bounds.origin.y.into(),
        width: bounds.size.width.into(),
        height: bounds.size.height.into(),
        display_id: display.as_ref().map(|display| u64::from(display.id())),
        display_uuid: display
            .and_then(|display| display.uuid().ok())
            .map(|id| id.to_string()),
        maximized: matches!(state, WindowBounds::Maximized(_)),
        fullscreen: matches!(state, WindowBounds::Fullscreen(_)),
    };
    let Some(directory) = path.parent() else {
        return;
    };
    let Ok(bytes) = serde_json::to_vec(&placement) else {
        return;
    };
    if fs::create_dir_all(directory).is_err() {
        return;
    }
    let temporary = path.with_extension("json.tmp");
    if fs::write(&temporary, bytes).is_ok() {
        let _ = fs::rename(temporary, path);
    }
}

pub fn restore(cx: &App) -> Option<(WindowBounds, DisplayId)> {
    let state: Placement = serde_json::from_slice(&fs::read(path()?).ok()?).ok()?;
    if ![state.x, state.y, state.width, state.height]
        .iter()
        .all(|value| value.is_finite())
        || state.width < 160.
        || state.height < 120.
    {
        return None;
    }
    let remembered = Bounds::new(
        point(px(state.x), px(state.y)),
        size(px(state.width), px(state.height)),
    );
    let displays = cx.displays();
    let display = displays
        .iter()
        .find(|display| {
            display.uuid().ok().is_some_and(|uuid| {
                state
                    .display_uuid
                    .as_ref()
                    .is_some_and(|saved| uuid.to_string() == *saved)
            })
        })
        .or_else(|| {
            displays
                .iter()
                .find(|display| state.display_id == Some(u64::from(display.id())))
        })
        .or_else(|| {
            displays
                .iter()
                .find(|display| display.bounds().contains(&remembered.center()))
        })?;

    let available = display.bounds();
    let clamp = |offset: Pixels, end: Pixels, length: Pixels, origin: Pixels| {
        origin.max(offset).min((end - length).max(offset))
    };
    let window_size = remembered.size.min(&available.size);
    let origin = point(
        clamp(
            available.left(),
            available.right(),
            window_size.width,
            remembered.origin.x,
        ),
        clamp(
            available.top(),
            available.bottom(),
            window_size.height,
            remembered.origin.y,
        ),
    );
    let rect = Bounds::new(origin, window_size);
    let bounds = if state.fullscreen {
        WindowBounds::Fullscreen(rect)
    } else if state.maximized {
        WindowBounds::Maximized(rect)
    } else {
        WindowBounds::Windowed(rect)
    };
    Some((bounds, display.id()))
}
