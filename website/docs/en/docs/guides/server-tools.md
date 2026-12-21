# Workbench, remote desktop and ACP

The **Control** menu reflects server capabilities and employee permissions. Confirm the target environment before using a control. For files on your computer, see [Desktop tasks and files](/en/docs/guides/local-tasks).

## Workbench

Open **Control → Workbench** and use the browser or terminal tab available to your account. To view a page, open a browser session and confirm its address. To inspect server-side files, open the terminal and check the environment and current folder. Browser access, terminal permissions and file locations depend on server configuration and isolation policies.

![The Workbench browser and terminal tabs and the Launch browser button](/guides/workbench-tabs-zh.jpg)

## Remote desktop

Open **Control → Remote Desktop**, check that the environment is ready and connect to the remote view. Once connected, you can adjust the resolution or frame rate in the streaming settings. Some deployments also show a mobile device tab, depending on host capabilities and permissions.

## ACP and Cloud collab

- **ACP** connects IDEs or configures coding runners on the server. If authorized, open **Control → ACP** to check runner status and enable the runner for an eligible expert. Desktop local tasks do not load ACP tools. [ACP reference](https://github.com/sudoprivacy/mosswork/blob/main/docs/acp.md)
- **Cloud collab (Beta)** under **Settings** can connect another mosswork instance. Remote experts run on their own instance, which also manages their workspace. [Cloud collab reference in Chinese](https://github.com/sudoprivacy/mosswork/blob/main/docs/bridge.md)
