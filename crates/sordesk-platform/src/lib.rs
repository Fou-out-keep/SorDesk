pub mod keymap;
pub mod traits;

#[cfg(unix)]
pub mod linux;
#[cfg(unix)]
pub mod linux_portal;
#[cfg(unix)]
pub mod linux_x11_sandbox;
#[cfg(windows)]
pub mod windows;

pub use keymap::{key_to_win_vk, key_to_x11_keysym, mouse_button_to_evdev};
pub use traits::{prune_ui_elements, AppLauncher, DesktopController, DisplayOps};

use std::path::PathBuf;
use std::sync::Arc;

/// Create the native OS DisplayOps implementation (Linux zbus/sysfs or Windows Win32).
pub fn create_display_ops() -> Arc<dyn DisplayOps> {
    #[cfg(unix)]
    {
        Arc::new(linux::LinuxDisplayOps::new())
    }
    #[cfg(windows)]
    {
        Arc::new(windows::WindowsDisplayOps::new())
    }
}

/// Create the native OS AppLauncher implementation.
pub fn create_app_launcher() -> Arc<dyn AppLauncher> {
    #[cfg(unix)]
    {
        Arc::new(linux::LinuxAppLauncher::new())
    }
    #[cfg(windows)]
    {
        Arc::new(windows::WindowsAppLauncher::new())
    }
}

/// Create the native OS DesktopController (Linux Wayland Portal+PipeWire / Windows Win32 GDI+SendInput).
pub fn create_desktop_controller(data_dir: PathBuf) -> Arc<dyn DesktopController> {
    #[cfg(unix)]
    {
        if let Ok(disp) = std::env::var("SORDESK_X11_SANDBOX_DISPLAY") {
            let trimmed = disp.trim();
            if !trimmed.is_empty() {
                return Arc::new(linux_x11_sandbox::LinuxX11SandboxDesktop::new(
                    trimmed.to_string(),
                ));
            }
        }
        Arc::new(linux_portal::LinuxPortalController::new(data_dir))
    }
    #[cfg(windows)]
    {
        let _ = data_dir;
        Arc::new(windows::WindowsDesktopController::new())
    }
}
