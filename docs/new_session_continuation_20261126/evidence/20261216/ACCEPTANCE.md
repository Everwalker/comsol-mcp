# COMSOL MCP v0.2.0 限定验收 · 2026-12-17

[独立终审](v020-review.md)批准 R5-A 软件检查和 R5-B Mac ARM64 6.4.0.293 的 U09 限定验证（`UNIVERSAL_CORE_VERIFIED_SCOPED`）。[审签记录](../../../universal_mcp_execution/state/REVIEW.json)绑定源码 `7e54879cf789a9c32a58ebb4b794dda30170326e` 和账本 `f98a5bda6512e1e9b9bde5fdb3ca7dd8f4146de5`。其中打包待办反映审签时点。

## Wave 3 本地交付

按[安装与恢复指南](START.md)核对所选 ZIP 和共用 wheel 的 SHA-256。

|文件|SHA-256|
|---|---|
|comsol_mcp-0.2.0-py3-none-any.whl|`37e97a891421e3728d030a174d31c07bbeeb117b380ab817fb7d641426cfe02d`|
|macos_arm64/offline.zip|`1fa021fb02afbae7e376a51ea1fc97d87dc154d6412c6c4f15dec1bee0c285d2`|
|win_amd64/offline.zip|`7eb5e2bbdb343448c5b6f85bd36996f471b3c2b4bba9b4cc52a0fe3cab633b20`|

Mac ARM64 离线安装、依赖检查和 stdio 静态检查通过，实装代码 SHA-256 为 `8e68d6d506dd42a8bfe96b2fd470bc0ca6086428866b8f31d73bc3818b07c831`。本次未求解。Windows x64 已核验归档，目标机安装待验证。

[当前状态](../../state/CURRENT.json)保留 78 DONE / 1 BLOCKED。T48 BLOCKED 仅计尝试，275 个动作均保留 UNVERIFIED，`physical_validation_status=UNVERIFIED`。

## 历史 Freeze5 证据与限制

[逐组独审](T50a.md)和[总判](T50.md)先于正式签署。旧报告中的待签、拒绝和冻结时的 NOT_RUN 均按各自时点与候选解读。历史失败、UNKNOWN、UNVERIFIED 和未运行项保留。

- [桌面与权限](desktop.md)、[Mac 交接](mac-handoff.md)、[Windows 交接](windows-handoff.md)覆盖明确另存、关闭、同版受管重开，以及受限项目被拒后另一获准项目的 API 可用性。Windows 桌面脏态据行为和文件变化推断，内部标志 UNKNOWN。未证明自动接管活动窗口或系统拒权。
- U11 沿用 T49 已接受的修复版 `44c49e32` 两族四格及限定题内数值。Freeze5 未重做这四格求解。T48 原版求解前失败，其余未运行格保持原判。未授予物理或专项科学验证。
- 275 个动作、60 个测试及 427 条子断言的映射不能证明逐项实机通过。软件负控单列。
- 按用户决定跳过 Intel Mac 和 Mac 6.3，不计通过。Windows 原生服务及历史 56 GiB 条件不阻断本次交付。
