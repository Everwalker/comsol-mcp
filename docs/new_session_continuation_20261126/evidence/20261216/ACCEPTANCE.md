# Freeze5 通用核心交付 · 2026-12-16

独立终审已批准 U01–U12 的限定范围（`UNIVERSAL_CORE_VERIFIED_SCOPED`），未发现阻断项，无需返工。适用目标为 Windows x64 6.3.0.290、6.4.0.293 和 Mac ARM64 6.4.0.293。

## 从这里开始

1. 阅读[安装、使用与失败恢复指南](START.md)。按平台选一个本地离线 ZIP，先核对摘要。两份 ZIP 仅本地提供，未在此发布二进制文件。
2. 查看[批准的源码树](https://github.com/Everwalker/comsol-mcp/tree/f858ce6f71f191fa7346488b09ba2c2329428c52)。[正式审签](../../../universal_mcp_execution/state/REVIEW.json)列出源码、三表、共用轮包、平台包及实装摘要。批准仅适用于所列冻结身份。
3. [当前状态](../../state/CURRENT.json)记录交付进度。11 项目标检查全部完成，79 项中 78 项完成。唯一保留的 T48 历史失败按合同仅计尝试。

## 结论与证据

[逐组独审](T50a.md)和[总判](T50.md)先于正式签署。旧报告中的待签、拒绝和冻结时的 NOT_RUN 均按各自时点与候选解读。历史失败、UNKNOWN、UNVERIFIED 和未运行项保留。

- [桌面与权限](desktop.md)、[Mac 交接](mac-handoff.md)、[Windows 交接](windows-handoff.md)覆盖明确另存、关闭、同版受管重开，以及受限项目被拒后另一获准项目的 API 可用性。Windows 桌面脏态据行为和文件变化推断，内部标志 UNKNOWN。未证明自动接管活动窗口或系统拒权。
- U11 沿用 T49 已接受的修复版 `44c49e32` 两族四格及限定题内数值。Freeze5 未重做这四格求解。T48 原版求解前失败，其余未运行格保持原判。未授予物理或专项科学验证。
- 275 个动作、60 个测试及 427 条子断言的映射不能证明逐项实机通过。软件负控单列。
- 按用户决定跳过 Intel Mac 和 Mac 6.3，不计通过。Windows 原生服务及历史 56 GiB 条件不阻断本次交付。
