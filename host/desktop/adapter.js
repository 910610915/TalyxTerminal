(() => {
  const api = window.pywebview.api;
  window.talyxDesktop = Object.freeze({
    openWorkspaceWindow: workspaceId => api.open_workspace(workspaceId),
    onWorkspaceRequested: callback => {
      const listener = event => callback(event.detail);
      window.addEventListener('talyx-desktop-workspace', listener);
      return () => window.removeEventListener('talyx-desktop-workspace', listener);
    },
    onExitRequested: callback => {
      const listener = event => callback(event.detail);
      window.addEventListener('talyx-desktop-exit', listener);
      void api.listen_exit(true).then(request => { if (request) callback(request); });
      return () => {
        window.removeEventListener('talyx-desktop-exit', listener);
        void api.listen_exit(false);
      };
    },
    setZoom: factor => api.set_zoom(factor),
    minimizeWindow: () => api.minimize_window(),
    capturePanel: (workspace, panel) => api.capture_panel(workspace, panel),
    saveWorkspacePreview: workspace => api.save_workspace_preview(workspace),
    getWorkspacePreview: workspace => api.get_workspace_preview(workspace),
    toggleMaximizeWindow: () => api.toggle_maximize_window(),
    closeWindow: () => api.close_window(),
    isWindowMaximized: () => api.window_maximized(),
    onWindowStateChanged: callback => {
      const listener = event => callback(event.detail);
      window.addEventListener('talyx-desktop-window', listener);
      return () => window.removeEventListener('talyx-desktop-window', listener);
    },
    dragWindow: () => api.drag_window(),
    resizeWindow: edge => api.resize_window(edge),
    openFolder: path => api.open_folder(path),
    pickPath: options => api.pick_path(options ?? {}),
    requestExit: () => api.request_exit(),
    installUpdate: () => api.install_update(),
    confirmExit: requestId => api.confirm_exit(requestId),
    cancelExit: requestId => api.cancel_exit(requestId),
  });
  window.dispatchEvent(new Event('talyx-desktop-ready'));
})();
