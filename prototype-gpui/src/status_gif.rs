use std::{io::Cursor, sync::Arc};

use gpui_kit::{App, Asset, RenderImage};
use image::{AnimationDecoder, Frame, codecs::gif::GifDecoder, imageops};

pub const PANEL_COLOR: u32 = crate::palette::SURFACE;

// Tk expresses the original 40-point image size in points (72 per inch).
pub const LOGICAL_SIZE: f32 = 40. * (96. / 72.);

pub struct StatusGif;

impl Asset for StatusGif {
    type Source = u32;
    type Output = Option<Arc<RenderImage>>;

    fn load(
        physical_size: u32,
        _: &mut App,
    ) -> impl Future<Output = Self::Output> + Send + 'static {
        async move {
            let decoder = GifDecoder::new(Cursor::new(include_bytes!(
                "../../assets/unzip_running.gif"
            )))
            .ok()?;
            let mut frames = Vec::new();
            let background = [
                (PANEL_COLOR >> 16) as u8,
                (PANEL_COLOR >> 8) as u8,
                PANEL_COLOR as u8,
            ];
            for frame in decoder.into_frames() {
                let frame = frame.ok()?;
                let delay = frame.delay();
                let mut pixels = frame.into_buffer();
                for pixel in pixels.pixels_mut() {
                    let alpha = u16::from(pixel[3]);
                    for channel in &mut pixel.0[..3] {
                        *channel = ((u16::from(*channel) * alpha + 127) / 255) as u8;
                    }
                }

                let mut scaled = imageops::resize(
                    &pixels,
                    physical_size,
                    physical_size,
                    imageops::FilterType::Lanczos3,
                );
                for pixel in scaled.pixels_mut() {
                    let clear = 255 - u16::from(pixel[3]);
                    for (channel, background) in pixel.0[..3].iter_mut().zip(background) {
                        let under = ((u16::from(background) * clear + 127) / 255) as u8;
                        *channel = channel.saturating_add(under);
                    }
                    // GPUI uploads BGRA data. Flattening against the panel also avoids
                    // introducing transparent edges during GPU texture sampling.
                    pixel.0.swap(0, 2);
                    pixel[3] = 255;
                }
                frames.push(Frame::from_parts(scaled, 0, 0, delay));
            }
            if frames.is_empty() {
                return None;
            }
            Some(Arc::new(RenderImage::new(frames)))
        }
    }
}
