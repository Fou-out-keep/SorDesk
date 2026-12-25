pub mod keymap;
pub mod traits;

#[cfg(unix)]
pub mod linux;
#[cfg(windows)]
pub mod windows;

pub use keymap::key_to_win_vk;
pub use traits::{AppLauncher, DesktopController, DisplayOps};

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
