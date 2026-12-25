import 'dart:async';
import 'dart:math' as math;
import 'dart:ui';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:get/get.dart';
import '../../common/ai_bridge.dart';
import '../../common/widgets/ai_settings_sheet.dart';

const Color _kRdAccent = Color(0xFF0EA5E9);
const Color _kRdAccentLight = Color(0xFF2DD4BF);
const Color _kRdDarkBg = Color(0xFF0F1526);
const Color _kRdDarkCard = Color(0xFF172038);
const Color _kRdLightCard = Color(0xFFF1F5F9);
const Color _kRdLightBorder = Color(0xFFCBD5E1);

/// Flagship frosted-glass AI Voice Orb & Control Drawer mounted over
/// RustDesk's native 60fps remote desktop canvas.
class AiVoiceOverlay extends StatefulWidget {
  final String sessionKey;
  final void Function(String text) sendProtocolMessage;
  final Future<void> Function(bool enable)? onSoftKeyboardToggle;
  final Future<void> Function()? onOpenTerminal;

  const AiVoiceOverlay({
    Key? key,
    required this.sessionKey,
    required this.sendProtocolMessage,
    this.onSoftKeyboardToggle,
    this.onOpenTerminal,
  }) : super(key: key);

  @override
  State<AiVoiceOverlay> createState() => _AiVoiceOverlayState();
}

class _AiVoiceOverlayState extends State<AiVoiceOverlay>
    with SingleTickerProviderStateMixin {
  final AiBridge _ai = AiBridge.instance;
  final TextEditingController _textCtrl = TextEditingController();
  final FocusNode _textFocus = FocusNode();
  final ScrollController _scrollCtrl = ScrollController();

  late final AnimationController _pulseCtrl;
  bool _textInputMode = false;
  bool _orbIdleDim = false;
  bool _holdingPtt = false;
  int? _activePointer;
  double _orbRight = 14;
  double _orbBottom = 72;
  double _pressStartY = 0;
  Timer? _idleTimer;
  Worker? _feedWorker;

  static const List<double> _barEnvelope = [
    0.45,
    0.72,
    0.92,
    1.00,
    0.92,
    0.72,
    0.45,
  ];

  static const List<Map<String, String>> _quickPrompts = [
    {'label': '看当前屏幕', 'prompt': '帮我看看当前电脑屏幕上显示了什么，简单告诉我'},
    {'label': '电脑状态', 'prompt': '帮我看看电脑内存、磁盘和正在运行的软件'},
    {'label': '打开微信', 'prompt': '帮我打开微信'},
    {'label': '打开 VSCode', 'prompt': '帮我打开 VSCode'},
  ];

  @override
  void initState() {
    super.initState();
    _pulseCtrl = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 900),
    )..repeat(reverse: true);

    _ai.attachClientSession(widget.sessionKey, widget.sendProtocolMessage);
    _scheduleIdleDim();

    _feedWorker = ever(_ai.feed, (_) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_scrollCtrl.hasClients) {
          _scrollCtrl.animateTo(
            _scrollCtrl.position.maxScrollExtent,
            duration: const Duration(milliseconds: 200),
            curve: Curves.easeOut,
          );
        }
      });
    });
  }

  @override
  void dispose() {
    _idleTimer?.cancel();
    _feedWorker?.dispose();
    _pulseCtrl.dispose();
    if (_textInputMode) {
      widget.onSoftKeyboardToggle?.call(false);
    }
    _ai.detachClientSession(widget.sessionKey);
    _textCtrl.dispose();
    _textFocus.dispose();
    _scrollCtrl.dispose();
    super.dispose();
  }

  void _scheduleIdleDim() {
    _idleTimer?.cancel();
    if (_orbIdleDim && mounted) setState(() => _orbIdleDim = false);
    _idleTimer = Timer(const Duration(seconds: 4), () {
      if (mounted &&
          !_ai.panelOpen.value &&
          !_ai.isRecording.value &&
          !_ai.isRunning.value) {
        setState(() => _orbIdleDim = true);
      }
    });
  }

  // ==================== WeChat-Style Raw Pointer Push-to-Talk ====================
  // Uses raw Listener instead of GestureDetector.onLongPress so:
  // 1) Recording starts at 0ms (no 500ms long-press lag)
  // 2) Flutter's Gesture Arena NEVER steals or drops ACTION_UP
  void _onPttPointerDown(PointerDownEvent e) {
    if (_activePointer != null) return;
    _activePointer = e.pointer;
    _pressStartY = e.position.dy;
    _scheduleIdleDim();
    setState(() => _holdingPtt = true);
    HapticFeedback.mediumImpact();
    unawaited(_ai.startVoiceRecord());
  }

  void _onPttPointerMove(PointerMoveEvent e) {
    if (e.pointer != _activePointer) return;
    final dy = _pressStartY - e.position.dy;
    final wantCancel = dy > 60;
    if (wantCancel != _ai.recordCancelling.value) {
      HapticFeedback.selectionClick();
      _ai.recordCancelling.value = wantCancel;
    }
  }

  void _onPttPointerUp(PointerUpEvent e) {
    if (e.pointer != _activePointer) return;
    _activePointer = null;
    if (mounted) setState(() => _holdingPtt = false);
    HapticFeedback.lightImpact();
    unawaited(_ai.stopVoiceRecordAndSend());
    _scheduleIdleDim();
  }

  void _onPttPointerCancel(PointerCancelEvent e) {
    if (e.pointer != _activePointer) return;
    _activePointer = null;
    if (mounted) setState(() => _holdingPtt = false);
    unawaited(_ai.cancelVoiceRecord());
    _scheduleIdleDim();
  }

  // ==================== Soft Keyboard Coordination ====================
  Future<void> _enterTextInputMode() async {
    HapticFeedback.selectionClick();
    setState(() => _textInputMode = true);
    if (widget.onSoftKeyboardToggle != null) {
      await widget.onSoftKeyboardToggle!(true);
    }
    await Future.delayed(const Duration(milliseconds: 80));
    if (!mounted || !_textInputMode) return;
    _textFocus.requestFocus();
    try {
      await SystemChannels.textInput.invokeMethod('TextInput.show');
    } catch (_) {}
  }

  Future<void> _ensureTextKeyboardShown() async {
    if (widget.onSoftKeyboardToggle != null) {
      await widget.onSoftKeyboardToggle!(true);
    }
    if (!mounted) return;
    if (!_textFocus.hasFocus) {
      _textFocus.requestFocus();
    }
    try {
      await SystemChannels.textInput.invokeMethod('TextInput.show');
    } catch (_) {}
  }

  Future<void> _exitTextInputMode({bool switchToVoice = true}) async {
    _textFocus.unfocus();
    if (switchToVoice) {
      if (mounted) {
        setState(() => _textInputMode = false);
      } else {
        _textInputMode = false;
      }
    }
    if (widget.onSoftKeyboardToggle != null) {
      await widget.onSoftKeyboardToggle!(false);
    }
  }

  void _closeDrawer() {
    unawaited(_exitTextInputMode(switchToVoice: false));
    _ai.panelOpen.value = false;
    _scheduleIdleDim();
  }

  void _submitText() {
    final txt = _textCtrl.text.trim();
    if (txt.isEmpty) return;
    _textCtrl.clear();
    unawaited(_exitTextInputMode(switchToVoice: false));
    if (_ai.pendingClarify.value != null) {
      _ai.sendClarifyReply(txt);
    } else {
      _ai.sendTextTask(txt);
    }
  }

  void _snapOrbToEdge(double screenW) {
    final centerFromRight = _orbRight + 27;
    setState(() {
      if (centerFromRight > screenW / 2) {
        _orbRight = (screenW - 68).clamp(12.0, 2000.0);
      } else {
        _orbRight = 14.0;
      }
    });
    _scheduleIdleDim();
  }

  String _formatDuration(int sec) {
    final m = (sec ~/ 60).toString().padLeft(2, '0');
    final s = (sec % 60).toString().padLeft(2, '0');
    return '$m:$s';
  }

  @override
  Widget build(BuildContext context) {
    final mq = MediaQuery.of(context);
    final size = mq.size;
    final rawBottomInset = mq.viewInsets.bottom;

    return LayoutBuilder(builder: (context, constraints) {
      final availH =
          constraints.maxHeight.isFinite ? constraints.maxHeight : size.height;
      // Avoid double-applying keyboard inset if ancestor Scaffold already resized!
      final bottomInset =
          (rawBottomInset > 0 && availH + 40 < size.height) ? 0.0 : rawBottomInset;
      final usableH = (availH - bottomInset).clamp(160.0, 2000.0);

      return Obx(() {
      final panelOpen = _ai.panelOpen.value;
      final rec = _ai.isRecording.value || _holdingPtt;
      final cancel = _ai.recordCancelling.value;
      final run = _ai.isRunning.value || _ai.isSending.value;
      final ready = _ai.hostReady.value;
      final notice = _ai.toastNotice.value;
      final showReplyCard =
          !panelOpen && !rec && !run && _ai.showFloatingReply.value;

      return Stack(
        fit: StackFit.expand,
        clipBehavior: Clip.none,
        children: [
          // 1. Compact Floating Execution Pill (when panel collapsed & AI is working)
          if (!panelOpen && !rec && run)
            Positioned(
              left: 16,
              right: 84,
              bottom: _orbBottom + 6,
              child: _buildFloatingRunningPill(),
            ),

          // 2. Auto-dismissing Floating Reply Card (when panel collapsed & AI just finished)
          if (showReplyCard)
            Positioned(
              left: 14,
              right: 14,
              bottom: _orbBottom + 72,
              child: _buildFloatingReplyCard(),
            ),

          // 3. Edge-Snapping Floating AI Orb (Tap = Open Drawer, Drag = Move; zero gesture conflict!)
          if (!panelOpen)
            Positioned(
              right: _orbRight,
              bottom: _orbBottom,
              child: Material(
                color: Colors.transparent,
                child: AnimatedOpacity(
                  duration: const Duration(milliseconds: 280),
                  opacity: (_orbIdleDim && !rec && !run) ? 0.72 : 1.0,
                  child: GestureDetector(
                    key: const Key('rdai_floating_orb'),
                    onTap: () {
                      HapticFeedback.selectionClick();
                      _scheduleIdleDim();
                      _ai.dismissFloatingReply();
                      _ai.panelOpen.value = true;
                      if (!_ai.hostReady.value) _ai.sendPing();
                    },
                    onPanUpdate: (d) {
                      _scheduleIdleDim();
                      setState(() {
                        _orbRight = (_orbRight - d.delta.dx)
                            .clamp(10.0, (size.width - 66.0).clamp(10.0, 2000.0));
                        _orbBottom = (_orbBottom - d.delta.dy)
                            .clamp(16.0, (size.height - 96.0).clamp(16.0, 2000.0));
                      });
                    },
                    onPanEnd: (_) => _snapOrbToEdge(size.width),
                    child: _buildOrbVisual(
                        rec: rec, cancel: cancel, run: run, ready: ready),
                  ),
                ),
              ),
            ),

          // 4. Native RustDesk-Styled Control Sheet (auto-compacts in text/keyboard mode so desktop stays visible!)
          if (panelOpen)
            Builder(builder: (ctx) {
              final compactKb = _textInputMode;
              final isDark = Theme.of(ctx).brightness == Brightness.dark;
              final sheetBg =
                  isDark ? const Color(0xF210172B) : const Color(0xFAFFFFFF);
              final sheetBorder =
                  isDark ? const Color(0x5538BDF8) : _kRdLightBorder;
              final dividerColor =
                  isDark ? const Color(0x2638BDF8) : _kRdLightBorder;
              return Positioned(
                left: 10,
                right: 10,
                bottom: bottomInset > 0 ? bottomInset + 4 : 10,
                child: Material(
                  color: Colors.transparent,
                  child: ClipRRect(
                    borderRadius: BorderRadius.circular(compactKb ? 16 : 18),
                    child: BackdropFilter(
                      filter: ImageFilter.blur(sigmaX: 16, sigmaY: 16),
                      child: Container(
                        key: const Key('rdai_control_drawer'),
                        constraints: BoxConstraints(
                          maxHeight: compactKb
                              ? (usableH * 0.34).clamp(136.0, 200.0)
                              : math.min(
                                  (usableH * 0.46).clamp(292.0, 480.0),
                                  (usableH - 10.0).clamp(220.0, 480.0),
                                ),
                        ),
                        decoration: BoxDecoration(
                          color: sheetBg,
                          borderRadius:
                              BorderRadius.circular(compactKb ? 16 : 18),
                          border: Border.all(
                            color: sheetBorder,
                            width: 1,
                          ),
                          boxShadow: [
                            BoxShadow(
                              color: isDark
                                  ? const Color(0x88000000)
                                  : const Color(0x33000000),
                              blurRadius: 22,
                              offset: const Offset(0, 8),
                            )
                          ],
                        ),
                        child: Column(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            _buildSheetHeader(compactKb: compactKb, isDark: isDark),
                            if (!compactKb) ...[
                              _buildBrainSegmentedControl(isDark: isDark),
                              const SizedBox(height: 6),
                              _buildQuickOpsBar(isDark: isDark),
                              const SizedBox(height: 6),
                              Divider(height: 1, color: dividerColor),
                            ],
                            _buildConfirmBanner(),
                            _buildClarifyBanner(isDark: isDark),
                            Flexible(
                                child: _buildBody(
                                    compactKb: compactKb, isDark: isDark)),
                            Divider(height: 1, color: dividerColor),
                            _buildBottomBar(
                                compactKb: compactKb, isDark: isDark),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
              );
            }),

          // 5. TOPMOST Z-ORDER: WeChat-style Center Voice Recording HUD (never occluded by drawer!)
          if (rec)
            Positioned(
              left: 24,
              right: 24,
              top: (size.height * 0.28).clamp(110.0, 320.0),
              child: IgnorePointer(child: _buildRecordingHud(cancel)),
            ),

          // 6. TOPMOST Z-ORDER: Crisp Notice Pill (always visible above drawer!)
          if (!rec && notice.isNotEmpty)
            Positioned(
              left: 28,
              right: 28,
              top: (size.height * 0.34).clamp(140.0, 360.0),
              child: IgnorePointer(child: _buildNoticePill(notice)),
            ),
        ],
      );
    });
    });
  }

  Widget _buildNoticePill(String text) {
    return Center(
      child: Container(
        key: const Key('rdai_notice_pill'),
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
        decoration: BoxDecoration(
          color: const Color(0xE61E293B),
          borderRadius: BorderRadius.circular(18),
          border: Border.all(color: const Color(0x80F59E0B), width: 1),
          boxShadow: const [
            BoxShadow(
              color: Color(0x66000000),
              blurRadius: 12,
              offset: Offset(0, 4),
            ),
          ],
        ),
        child: Text(
          text,
          maxLines: 2,
          textAlign: TextAlign.center,
          style: const TextStyle(
            color: Color(0xFFFDE68A),
            fontSize: 12.5,
            fontWeight: FontWeight.w500,
          ),
        ),
      ),
    );
  }

  Widget _buildOrbVisual({
    required bool rec,
    required bool cancel,
    required bool run,
    required bool ready,
  }) {
    final List<Color> grad = rec
        ? (cancel
            ? const [Color(0xFF991B1B), Color(0xFF7F1D1D)]
            : const [Color(0xFFEF4444), Color(0xFFDC2626)])
        : run
            ? const [Color(0xFF0284C7), Color(0xFF14B8A6)]
            : const [Color(0xFF1E2B6B), Color(0xFF0284C7), Color(0xFF14B8A6)];

    return AnimatedBuilder(
      animation: _pulseCtrl,
      builder: (_, __) {
        final glow = (rec || run) ? (14.0 + _pulseCtrl.value * 10.0) : 12.0;
        return AnimatedContainer(
          duration: const Duration(milliseconds: 160),
          width: rec ? 62 : 54,
          height: rec ? 62 : 54,
          decoration: BoxDecoration(
            shape: BoxShape.circle,
            gradient: LinearGradient(
              begin: Alignment.topLeft,
              end: Alignment.bottomRight,
              colors: grad,
            ),
            border: Border.all(
              color: rec ? const Color(0xFFFECACA) : const Color(0xCCBAE6FD),
              width: rec ? 2.2 : 1.5,
            ),
            boxShadow: [
              BoxShadow(
                color: rec ? const Color(0x99EF4444) : const Color(0x8838BDF8),
                blurRadius: glow,
                spreadRadius: rec ? 2 : 0,
              )
            ],
          ),
          child: Stack(
            alignment: Alignment.center,
            children: [
              Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Icon(
                    rec
                        ? (cancel
                            ? Icons.close_rounded
                            : Icons.graphic_eq_rounded)
                        : run
                            ? Icons.auto_awesome_rounded
                            : Icons.mic_rounded,
                    color: Colors.white,
                    size: rec ? 24 : 21,
                  ),
                  const SizedBox(height: 1),
                  Text(
                    rec ? (cancel ? '取消' : '松开') : 'AI',
                    style: const TextStyle(
                      color: Colors.white,
                      fontSize: 9.5,
                      fontWeight: FontWeight.w700,
                      letterSpacing: 0.4,
                      height: 1.0,
                    ),
                  ),
                ],
              ),
              Positioned(
                top: 5,
                right: 6,
                child: Container(
                  width: 8.5,
                  height: 8.5,
                  decoration: BoxDecoration(
                    shape: BoxShape.circle,
                    border: Border.all(color: Colors.white, width: 1.2),
                    color: ready
                        ? const Color(0xFF22C55E)
                        : const Color(0xFFF59E0B),
                  ),
                ),
              ),
            ],
          ),
        );
      },
    );
  }

  Widget _buildRecordingHud(bool cancel) {
    return Material(
      color: Colors.transparent,
      child: Center(
        child: ClipRRect(
          borderRadius: BorderRadius.circular(24),
          child: BackdropFilter(
            filter: ImageFilter.blur(sigmaX: 16, sigmaY: 16),
            child: AnimatedContainer(
              key: const Key('rdai_recording_hud'),
              duration: const Duration(milliseconds: 120),
              width: 224,
              padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
              decoration: BoxDecoration(
                color: cancel
                    ? const Color(0xEC991B1B)
                    : const Color(0xEB0F172A),
                borderRadius: BorderRadius.circular(24),
                border: Border.all(
                  color: cancel
                      ? const Color(0xFFFCA5A5)
                      : const Color(0xFF22C55E),
                  width: 1.4,
                ),
                boxShadow: [
                  BoxShadow(
                    color: cancel
                        ? const Color(0x66EF4444)
                        : const Color(0x5522C55E),
                    blurRadius: 24,
                    offset: const Offset(0, 8),
                  )
                ],
              ),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  if (cancel)
                    const Icon(Icons.undo_rounded,
                        color: Color(0xFFFECACA), size: 32)
                  else
                    SizedBox(
                      height: 34,
                      child: Obx(() {
                        final lvl = _ai.recordLevel.value;
                        return AnimatedBuilder(
                          animation: _pulseCtrl,
                          builder: (_, __) {
                            return Row(
                              mainAxisSize: MainAxisSize.min,
                              crossAxisAlignment: CrossAxisAlignment.center,
                              children: List.generate(7, (idx) {
                                final wave = 0.72 +
                                    0.28 *
                                        math
                                            .sin(_pulseCtrl.value *
                                                    math.pi *
                                                    2 +
                                                idx * 0.85)
                                            .abs();
                                final amp =
                                    (0.18 + lvl * 0.82) * _barEnvelope[idx] * wave;
                                final h = (7.0 + amp * 26.0).clamp(7.0, 33.0);
                                return AnimatedContainer(
                                  duration: const Duration(milliseconds: 80),
                                  width: 4.5,
                                  height: h,
                                  margin:
                                      const EdgeInsets.symmetric(horizontal: 3),
                                  decoration: BoxDecoration(
                                    color: const Color(0xFF4ADE80),
                                    borderRadius: BorderRadius.circular(4),
                                  ),
                                );
                              }),
                            );
                          },
                        );
                      }),
                    ),
                  const SizedBox(height: 10),
                  Obx(() => Text(
                        cancel
                            ? '松开手指，取消发送'
                            : '松开发送 · ${_formatDuration(_ai.recordSeconds.value)}',
                        style: const TextStyle(
                          color: Colors.white,
                          fontSize: 14,
                          fontWeight: FontWeight.w600,
                        ),
                      )),
                  const SizedBox(height: 4),
                  Text(
                    cancel ? '已进入取消区域' : '手指上滑，取消发送',
                    style: TextStyle(
                      color: cancel
                          ? const Color(0xFFFECACA)
                          : const Color(0xFF94A3B8),
                      fontSize: 11.5,
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildFloatingRunningPill() {
    return Material(
      color: Colors.transparent,
      child: ClipRRect(
        borderRadius: BorderRadius.circular(20),
        child: BackdropFilter(
          filter: ImageFilter.blur(sigmaX: 12, sigmaY: 12),
          child: Container(
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
            decoration: BoxDecoration(
              color: const Color(0xDD0F172A),
              borderRadius: BorderRadius.circular(20),
              border: Border.all(color: const Color(0x8038BDF8), width: 1),
            ),
            child: Row(
              children: [
                const SizedBox(
                  width: 15,
                  height: 15,
                  child: CircularProgressIndicator(
                    strokeWidth: 2,
                    valueColor:
                        AlwaysStoppedAnimation<Color>(Color(0xFF38BDF8)),
                  ),
                ),
                const SizedBox(width: 10),
                Expanded(
                  child: Text(
                    _ai.statusHint.value,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                        color: Colors.white,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w500),
                  ),
                ),
                GestureDetector(
                  onTap: _ai.sendStop,
                  child: Container(
                    padding:
                        const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                    decoration: BoxDecoration(
                      color: const Color(0x40EF4444),
                      borderRadius: BorderRadius.circular(10),
                    ),
                    child: const Text('停止',
                        style:
                            TextStyle(color: Color(0xFFFCA5A5), fontSize: 11.5)),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildFloatingReplyCard() {
    return Material(
      color: Colors.transparent,
      child: GestureDetector(
        onTap: () {
          _ai.dismissFloatingReply();
          _ai.panelOpen.value = true;
        },
        onHorizontalDragEnd: (_) => _ai.dismissFloatingReply(),
        child: ClipRRect(
          borderRadius: BorderRadius.circular(18),
          child: BackdropFilter(
            filter: ImageFilter.blur(sigmaX: 14, sigmaY: 14),
            child: Container(
              padding: const EdgeInsets.fromLTRB(14, 10, 10, 10),
              decoration: BoxDecoration(
                color: const Color(0xE00F172A),
                borderRadius: BorderRadius.circular(18),
                border: Border.all(color: const Color(0x6638BDF8), width: 1),
              ),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Padding(
                    padding: EdgeInsets.only(top: 2),
                    child: Icon(Icons.auto_awesome_rounded,
                        color: Color(0xFF38BDF8), size: 17),
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      _ai.lastReply.value,
                      maxLines: 3,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                          color: Colors.white, fontSize: 12.5, height: 1.35),
                    ),
                  ),
                  GestureDetector(
                    onTap: _ai.dismissFloatingReply,
                    child: const Padding(
                      padding: EdgeInsets.only(left: 6),
                      child: Icon(Icons.close_rounded,
                          color: Color(0xFF94A3B8), size: 17),
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  String _brainShortLabel(String mode) {
    switch (mode) {
      case 'openai':
        return '备用云端';
      case 'hybrid':
        return '智能混合';
      default:
        return '主大脑';
    }
  }

  void _cycleBrainMode() {
    HapticFeedback.selectionClick();
    final cur = _ai.brainMode.value;
    _ai.brainMode.value =
        cur == 'local' ? 'openai' : (cur == 'openai' ? 'hybrid' : 'local');
  }

  Widget _buildSheetHeader({bool compactKb = false, bool isDark = true}) {
    final titleColor = isDark ? Colors.white : Colors.black87;
    final subIconColor = isDark ? Colors.white60 : Colors.black54;
    final handleColor = isDark ? Colors.white24 : Colors.black26;
    return GestureDetector(
      behavior: HitTestBehavior.opaque,
      onVerticalDragEnd: (d) {
        if ((d.primaryVelocity ?? 0) > 200) {
          _closeDrawer();
        }
      },
      child: Padding(
        padding: compactKb
            ? const EdgeInsets.fromLTRB(12, 4, 6, 2)
            : const EdgeInsets.fromLTRB(16, 8, 8, 6),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            if (!compactKb)
              Container(
                width: 36,
                height: 4,
                margin: const EdgeInsets.only(bottom: 8),
                decoration: BoxDecoration(
                  color: handleColor,
                  borderRadius: BorderRadius.circular(4),
                ),
              ),
            Obx(() => Row(
                  children: [
                    Expanded(
                      child: GestureDetector(
                        behavior: HitTestBehavior.opaque,
                        onTap: _ai.sendPing,
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Container(
                              width: 8,
                              height: 8,
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                color: _ai.hostReady.value
                                    ? const Color(0xFF16A34A)
                                    : const Color(0xFFF59E0B),
                              ),
                            ),
                            const SizedBox(width: 6),
                            Flexible(
                              child: Text(
                                'SorDesk AI',
                                maxLines: 1,
                                overflow: TextOverflow.ellipsis,
                                style: TextStyle(
                                  color: titleColor,
                                  fontSize: compactKb ? 13 : 14.5,
                                  fontWeight: FontWeight.w700,
                                ),
                              ),
                            ),
                            if (!compactKb) ...[
                              const SizedBox(width: 6),
                              Container(
                                padding: const EdgeInsets.symmetric(
                                    horizontal: 6, vertical: 2),
                                decoration: BoxDecoration(
                                  color: _ai.hostReady.value
                                      ? (isDark
                                          ? const Color(0x2622C55E)
                                          : const Color(0xFFDCFCE7))
                                      : (isDark
                                          ? const Color(0x26F59E0B)
                                          : const Color(0xFFFEF3C7)),
                                  borderRadius: BorderRadius.circular(10),
                                ),
                                child: Text(
                                  _ai.hostReady.value ? '已连接' : '重连',
                                  style: TextStyle(
                                    color: _ai.hostReady.value
                                        ? (isDark
                                            ? const Color(0xFF4ADE80)
                                            : const Color(0xFF16A34A))
                                        : const Color(0xFFF59E0B),
                                    fontSize: 10.5,
                                    fontWeight: FontWeight.w600,
                                  ),
                                ),
                              ),
                            ],
                            if (compactKb) ...[
                              const SizedBox(width: 8),
                              GestureDetector(
                                onTap: _cycleBrainMode,
                                child: Container(
                                  padding: const EdgeInsets.symmetric(
                                      horizontal: 8, vertical: 3),
                                  decoration: BoxDecoration(
                                    color: isDark ? _kRdDarkCard : _kRdLightCard,
                                    borderRadius: BorderRadius.circular(8),
                                    border: Border.all(
                                        color: _kRdAccent.withOpacity(0.45)),
                                  ),
                                  child: Text(
                                    _brainShortLabel(_ai.brainMode.value),
                                    style: const TextStyle(
                                        color: _kRdAccent,
                                        fontSize: 11,
                                        fontWeight: FontWeight.w500),
                                  ),
                                ),
                              ),
                            ],
                          ],
                        ),
                      ),
                    ),
                    if (!compactKb)
                      IconButton(
                        key: const Key('rdai_open_settings'),
                        visualDensity: VisualDensity.compact,
                        padding: EdgeInsets.zero,
                        constraints:
                            const BoxConstraints(minWidth: 32, minHeight: 32),
                        tooltip: '主机 AI 配置',
                        onPressed: () {
                          HapticFeedback.selectionClick();
                          unawaited(AiSettingsSheet.show(
                            context,
                            isRemoteClient: true,
                            onSoftKeyboardToggle: widget.onSoftKeyboardToggle,
                          ));
                        },
                        icon: const Icon(Icons.tune_rounded,
                            size: 19, color: _kRdAccent),
                      ),
                    if (!compactKb)
                      IconButton(
                        visualDensity: VisualDensity.compact,
                        padding: EdgeInsets.zero,
                        constraints:
                            const BoxConstraints(minWidth: 32, minHeight: 32),
                        tooltip: '清空对话',
                        onPressed: _ai.sendReset,
                        icon: Icon(Icons.delete_outline_rounded,
                            size: 19, color: subIconColor),
                      ),
                    IconButton(
                      key: const Key('rdai_close_drawer'),
                      visualDensity: VisualDensity.compact,
                      padding: EdgeInsets.zero,
                      constraints:
                          const BoxConstraints(minWidth: 30, minHeight: 30),
                      tooltip: '收起',
                      onPressed: _closeDrawer,
                      icon: Icon(Icons.keyboard_arrow_down_rounded,
                          size: 22, color: subIconColor),
                    ),
                  ],
                )),
          ],
        ),
      ),
    );
  }

  Widget _buildBrainSegmentedControl({bool isDark = true}) {
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 14),
      child: Obx(() {
        final mode = _ai.brainMode.value;
        return Container(
          padding: const EdgeInsets.all(3),
          decoration: BoxDecoration(
            color: isDark ? _kRdDarkCard : _kRdLightCard,
            borderRadius: BorderRadius.circular(10),
            border: Border.all(
                color: isDark ? Colors.white10 : _kRdLightBorder),
          ),
          child: Row(
            children: [
              _segmentItem('local', '主大脑', mode == 'local', isDark),
              _segmentItem('openai', '备用云端', mode == 'openai', isDark),
              _segmentItem('hybrid', '智能混合', mode == 'hybrid', isDark),
            ],
          ),
        );
      }),
    );
  }

  Widget _segmentItem(String value, String label, bool selected, bool isDark) {
    return Expanded(
      child: GestureDetector(
        onTap: () {
          HapticFeedback.selectionClick();
          _ai.brainMode.value = value;
        },
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 160),
          padding: const EdgeInsets.symmetric(vertical: 7),
          decoration: BoxDecoration(
            color: selected ? _kRdAccent : Colors.transparent,
            borderRadius: BorderRadius.circular(8),
          ),
          alignment: Alignment.center,
          child: Text(
            label,
            maxLines: 1,
            style: TextStyle(
              color: selected
                  ? Colors.white
                  : (isDark ? Colors.white60 : Colors.black54),
              fontSize: 12,
              fontWeight: selected ? FontWeight.w600 : FontWeight.w500,
            ),
          ),
        ),
      ),
    );
  }

  Future<void> _confirmLockScreen() async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('锁定远程电脑？'),
        content: const Text('将立即锁定被控主机桌面，远程查看需重新输入电脑系统密码解锁。'),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(false),
            child: const Text('取消'),
          ),
          ElevatedButton(
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFFDC2626),
              foregroundColor: Colors.white,
            ),
            onPressed: () => Navigator.of(ctx).pop(true),
            child: const Text('确认锁屏'),
          ),
        ],
      ),
    );
    if (ok == true) {
      unawaited(_ai.runHostOpsAction('lock_screen'));
    }
  }

  Widget _buildQuickOpsBar({bool isDark = true}) {
    final pillBg = isDark ? _kRdDarkCard : _kRdLightCard;
    final pillBorder = isDark ? Colors.white12 : _kRdLightBorder;
    final textColor = isDark ? Colors.white70 : Colors.black87;

    return Obx(() {
      final privOn = _ai.privacyScreenOn.value;
      final busy = _ai.opsBusy.value;

      Widget pill({
        required Key key,
        required IconData icon,
        required String label,
        required VoidCallback onTap,
        bool active = false,
        Color? activeColor,
      }) {
        final ac = activeColor ?? _kRdAccent;
        return Padding(
          padding: const EdgeInsets.only(right: 6),
          child: Material(
            color: active ? ac.withOpacity(isDark ? 0.24 : 0.14) : pillBg,
            borderRadius: BorderRadius.circular(8),
            child: InkWell(
              key: key,
              borderRadius: BorderRadius.circular(8),
              onTap: busy
                  ? null
                  : () {
                      HapticFeedback.selectionClick();
                      onTap();
                    },
              child: Container(
                padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 5),
                decoration: BoxDecoration(
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(
                    color: active ? ac.withOpacity(0.75) : pillBorder,
                    width: 1,
                  ),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(
                      icon,
                      size: 13.5,
                      color: active ? ac : _kRdAccent,
                    ),
                    const SizedBox(width: 4),
                    Text(
                      label,
                      style: TextStyle(
                        color: active ? ac : textColor,
                        fontSize: 11.5,
                        fontWeight: active ? FontWeight.w600 : FontWeight.w500,
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
        );
      }

      return SizedBox(
        height: 30,
        child: ListView(
          key: const Key('rdai_quick_ops_bar'),
          scrollDirection: Axis.horizontal,
          padding: const EdgeInsets.symmetric(horizontal: 14),
          children: [
            pill(
              key: const Key('rdai_ops_telemetry'),
              icon: Icons.memory_rounded,
              label: busy ? '查询中...' : '显存/状态',
              onTap: () => unawaited(_ai.runHostOpsAction('telemetry')),
            ),
            if (widget.onOpenTerminal != null)
              pill(
                key: const Key('rdai_ops_terminal'),
                icon: Icons.terminal_rounded,
                label: '远程终端',
                onTap: () => unawaited(widget.onOpenTerminal!.call()),
              ),
            pill(
              key: const Key('rdai_ops_privacy'),
              icon: privOn
                  ? Icons.visibility_off_rounded
                  : Icons.visibility_outlined,
              label: privOn ? '隐私屏·开' : '隐私屏',
              active: privOn,
              activeColor: const Color(0xFF16A34A),
              onTap: () => unawaited(_ai.runHostOpsAction('privacy_toggle')),
            ),
            pill(
              key: const Key('rdai_ops_lock'),
              icon: Icons.lock_outline_rounded,
              label: '锁屏',
              onTap: () => unawaited(_confirmLockScreen()),
            ),
            pill(
              key: const Key('rdai_ops_portal'),
              icon: Icons.screen_share_outlined,
              label: '控屏授权',
              onTap: () => unawaited(_ai.runHostOpsAction('portal_reauth')),
            ),
          ],
        ),
      );
    });
  }

  Widget _buildConfirmBanner() {
    return Obx(() {
      final c = _ai.pendingConfirm.value;
      if (c == null) return const SizedBox.shrink();
      final cid = (c['confirm_id'] ?? '').toString();
      final desc = (c['detail'] ?? c['reason'] ?? c['summary'] ?? '确认继续执行敏感操作？')
          .toString();
      return Container(
        color: const Color(0xCC451A03),
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
        child: Row(
          children: [
            const Icon(Icons.shield_outlined,
                color: Color(0xFFFBBF24), size: 18),
            const SizedBox(width: 8),
            Expanded(
              child: Text(
                desc,
                style: const TextStyle(color: Colors.white, fontSize: 12),
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
              ),
            ),
            TextButton(
              onPressed: () => _ai.sendConfirm(cid, false),
              child:
                  const Text('拒绝', style: TextStyle(color: Color(0xFFFCA5A5))),
            ),
            ElevatedButton(
              style: ElevatedButton.styleFrom(
                backgroundColor: const Color(0xFF16A34A),
                padding:
                    const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
              ),
              onPressed: () => _ai.sendConfirm(cid, true),
              child: const Text('允许',
                  style: TextStyle(color: Colors.white, fontSize: 12)),
            ),
          ],
        ),
      );
    });
  }

  Widget _buildClarifyBanner({bool isDark = true}) {
    return Obx(() {
      final c = _ai.pendingClarify.value;
      if (c == null) return const SizedBox.shrink();
      final q = (c['question'] ?? '请确认一下').toString();
      final rawOpts = c['options'];
      final opts = rawOpts is List
          ? rawOpts.map((e) => e.toString()).where((s) => s.isNotEmpty).toList()
          : <String>[];
      return Container(
        key: const Key('rdai_clarify_banner'),
        width: double.infinity,
        color: isDark ? const Color(0xFF1E293B) : const Color(0xFFEFF6FF),
        padding: const EdgeInsets.fromLTRB(14, 8, 14, 8),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          mainAxisSize: MainAxisSize.min,
          children: [
            Row(
              children: [
                const Icon(Icons.help_outline_rounded,
                    color: _kRdAccent, size: 16),
                const SizedBox(width: 6),
                Expanded(
                  child: Text(
                    q,
                    maxLines: 2,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                        color: isDark ? Colors.white : Colors.black87,
                        fontSize: 12.5,
                        fontWeight: FontWeight.w500),
                  ),
                ),
              ],
            ),
            if (opts.isNotEmpty) ...[
              const SizedBox(height: 6),
              Wrap(
                spacing: 6,
                runSpacing: 6,
                children: opts.map((opt) {
                  return GestureDetector(
                    onTap: () {
                      HapticFeedback.selectionClick();
                      _ai.sendClarifyReply(opt);
                    },
                    child: Container(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 10, vertical: 5),
                      decoration: BoxDecoration(
                        color: _kRdAccent.withOpacity(isDark ? 0.22 : 0.10),
                        borderRadius: BorderRadius.circular(8),
                        border: Border.all(color: _kRdAccent.withOpacity(0.5)),
                      ),
                      child: Text(
                        opt,
                        style: const TextStyle(
                            color: _kRdAccent,
                            fontSize: 12,
                            fontWeight: FontWeight.w500),
                      ),
                    ),
                  );
                }).toList(),
              ),
            ],
          ],
        ),
      );
    });
  }

  Widget _buildBody({bool compactKb = false, bool isDark = true}) {
    final textColor = isDark ? Colors.white : Colors.black87;
    final subColor = isDark ? Colors.white60 : Colors.black54;
    final chipBg = isDark ? _kRdDarkCard : _kRdLightCard;
    final chipBorder = isDark ? Colors.white12 : _kRdLightBorder;

    return Obx(() {
      if (_ai.feed.isEmpty && !_ai.isRunning.value && !_ai.isSending.value) {
        // When soft keyboard is open, hide quick chips & hint completely so upper desktop stays clear!
        if (compactKb) {
          return const SizedBox.shrink();
        }
        return SingleChildScrollView(
          padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Wrap(
                spacing: 8,
                runSpacing: 8,
                children: _quickPrompts.map((q) {
                  final lbl = q['label']!;
                  final ic = lbl.contains('屏幕')
                      ? Icons.visibility_outlined
                      : lbl.contains('状态')
                          ? Icons.monitor_heart_outlined
                          : lbl.contains('微信')
                              ? Icons.chat_bubble_outline_rounded
                              : Icons.code_rounded;
                  return Material(
                    color: chipBg,
                    borderRadius: BorderRadius.circular(10),
                    child: InkWell(
                      borderRadius: BorderRadius.circular(10),
                      onTap: () {
                        HapticFeedback.selectionClick();
                        _ai.sendTextTask(q['prompt']!);
                      },
                      child: Container(
                        padding: const EdgeInsets.symmetric(
                            horizontal: 11, vertical: 7.5),
                        decoration: BoxDecoration(
                          borderRadius: BorderRadius.circular(10),
                          border: Border.all(
                            color: isDark
                                ? const Color(0x4038BDF8)
                                : chipBorder,
                          ),
                        ),
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Icon(ic, size: 13.5, color: _kRdAccent),
                            const SizedBox(width: 5),
                            Text(
                              lbl,
                              style: TextStyle(
                                color: textColor,
                                fontSize: 12,
                                fontWeight: FontWeight.w500,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ),
                  );
                }).toList(),
              ),
              const SizedBox(height: 10),
              Text(
                '按住下方「按住 说话」即刻录音，松开发送、上滑取消',
                style: TextStyle(color: subColor, fontSize: 11.5),
              ),
            ],
          ),
        );
      }

      if (compactKb) {
        // Ultra-compact single-line status / latest message when soft keyboard is up
        final lastText = _ai.isRunning.value || _ai.isSending.value
            ? _ai.statusHint.value
            : (_ai.feed.isNotEmpty ? _ai.feed.last.text : '');
        if (lastText.isEmpty) return const SizedBox.shrink();
        return Padding(
          padding: const EdgeInsets.fromLTRB(12, 4, 12, 4),
          child: Row(
            children: [
              if (_ai.isRunning.value || _ai.isSending.value) ...[
                const SizedBox(
                  width: 12,
                  height: 12,
                  child: CircularProgressIndicator(
                    strokeWidth: 1.8,
                    valueColor: AlwaysStoppedAnimation<Color>(_kRdAccent),
                  ),
                ),
                const SizedBox(width: 7),
              ],
              Expanded(
                child: Text(
                  lastText,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(color: textColor, fontSize: 12),
                ),
              ),
            ],
          ),
        );
      }

      final showRunningRow = _ai.isRunning.value || _ai.isSending.value;
      return ListView.builder(
        controller: _scrollCtrl,
        shrinkWrap: true,
        padding: const EdgeInsets.fromLTRB(12, 10, 12, 6),
        itemCount: _ai.feed.length + (showRunningRow ? 1 : 0),
        itemBuilder: (_, i) {
          if (i >= _ai.feed.length) {
            return Padding(
              padding: const EdgeInsets.fromLTRB(2, 4, 2, 6),
              child: Row(
                children: [
                  const SizedBox(
                    width: 14,
                    height: 14,
                    child: CircularProgressIndicator(
                      strokeWidth: 2,
                      valueColor: AlwaysStoppedAnimation<Color>(_kRdAccent),
                    ),
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      _ai.statusHint.value,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(color: _kRdAccent, fontSize: 12.5),
                    ),
                  ),
                ],
              ),
            );
          }
          final item = _ai.feed[i];
          final isUser = item.kind == 'user';
          final isErr = item.kind == 'error';
          final bubbleBg = isUser
              ? _kRdAccent
              : isErr
                  ? (isDark
                      ? const Color(0xCC7F1D1D)
                      : const Color(0xFFFEE2E2))
                  : chipBg;
          final bubbleText = isUser
              ? Colors.white
              : isErr
                  ? (isDark
                      ? const Color(0xFFFECACA)
                      : const Color(0xFFB91C1C))
                  : textColor;
          return Align(
            alignment: isUser ? Alignment.centerRight : Alignment.centerLeft,
            child: GestureDetector(
              onLongPress: () {
                Clipboard.setData(ClipboardData(text: item.text));
                HapticFeedback.lightImpact();
                _ai.showNotice('已复制内容');
              },
              child: Container(
                constraints: const BoxConstraints(maxWidth: 300),
                margin: const EdgeInsets.only(bottom: 8),
                padding:
                    const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
                decoration: BoxDecoration(
                  color: bubbleBg,
                  borderRadius: BorderRadius.only(
                    topLeft: const Radius.circular(12),
                    topRight: const Radius.circular(12),
                    bottomLeft: Radius.circular(isUser ? 12 : 4),
                    bottomRight: Radius.circular(isUser ? 4 : 12),
                  ),
                ),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    if (!isUser && item.tag.isNotEmpty)
                      Padding(
                        padding: const EdgeInsets.only(bottom: 3),
                        child: Text(
                          item.tag,
                          style: const TextStyle(
                            color: _kRdAccent,
                            fontSize: 10,
                            fontWeight: FontWeight.w600,
                          ),
                        ),
                      ),
                    Row(
                      mainAxisSize: MainAxisSize.min,
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        if (isUser && item.tag == 'voice')
                          const Padding(
                            padding: EdgeInsets.only(right: 4, top: 2),
                            child: Icon(Icons.mic_rounded,
                                size: 13, color: Colors.white70),
                          ),
                        Flexible(
                          child: Text(
                            item.text,
                            style: TextStyle(
                              color: bubbleText,
                              fontSize: 13,
                              height: 1.35,
                            ),
                          ),
                        ),
                      ],
                    ),
                  ],
                ),
              ),
            ),
          );
        },
      );
    });
  }

  Widget _buildBottomBar({bool compactKb = false, bool isDark = true}) {
    final btnSurface = isDark ? _kRdDarkCard : _kRdLightCard;
    final btnBorder = isDark ? Colors.white12 : _kRdLightBorder;
    final iconColor = isDark ? Colors.white70 : Colors.black87;
    final textColor = isDark ? Colors.white : Colors.black87;

    return Padding(
      padding: compactKb
          ? const EdgeInsets.fromLTRB(10, 6, 10, 8)
          : const EdgeInsets.fromLTRB(12, 8, 12, 10),
      child: Obx(() {
        final rec = _ai.isRecording.value || _holdingPtt;
        final cancel = _ai.recordCancelling.value;
        final run = _ai.isRunning.value;
        final duplex = _ai.duplexCallActive.value;
        final speaking = _ai.isAiSpeaking.value;

        if (!_textInputMode && duplex) {
          // v2.3 Hands-Free Precision Direct Call Bar (Smart Turn v3.2 + Configured ASR/SenseVoice + Main Brain + Instant Barge-In)
          return Row(
            children: [
              Container(
                key: const Key('rdai_duplex_mode_chip'),
                height: 46,
                padding: const EdgeInsets.symmetric(horizontal: 10),
                decoration: BoxDecoration(
                  color: btnSurface,
                  borderRadius: BorderRadius.circular(10),
                  border: Border.all(
                      color: const Color(0xFF16A34A).withOpacity(0.55)),
                ),
                alignment: Alignment.center,
                child: const Text(
                  '免提直连',
                  style: TextStyle(
                      color: Color(0xFF16A34A),
                      fontSize: 12,
                      fontWeight: FontWeight.w600),
                ),
              ),
              const SizedBox(width: 8),
              Expanded(
                child: Container(
                  key: const Key('rdai_duplex_active_bar'),
                  height: 46,
                  padding: const EdgeInsets.symmetric(horizontal: 10),
                  decoration: BoxDecoration(
                    color: const Color(0xFF16A34A),
                    borderRadius: BorderRadius.circular(10),
                  ),
                  child: Row(
                    children: [
                      const Icon(Icons.graphic_eq_rounded,
                          color: Colors.white, size: 18),
                      const SizedBox(width: 6),
                      Expanded(
                        child: Text(
                          run ? '执行中 · 开口打断' : '免提中 · 直接说话',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(
                              color: Colors.white,
                              fontSize: 13,
                              fontWeight: FontWeight.w600),
                        ),
                      ),
                    ],
                  ),
                ),
              ),
              if (speaking || run) ...[
                const SizedBox(width: 8),
                Material(
                  color: const Color(0xFFD97706),
                  borderRadius: BorderRadius.circular(10),
                  child: InkWell(
                    key: const Key('rdai_barge_in_btn'),
                    borderRadius: BorderRadius.circular(10),
                    onTap: () {
                      HapticFeedback.mediumImpact();
                      _ai.bargeInInterrupt();
                    },
                    child: const SizedBox(
                      width: 46,
                      height: 46,
                      child: Icon(Icons.front_hand_rounded,
                          color: Colors.white, size: 19),
                    ),
                  ),
                ),
              ],
              const SizedBox(width: 8),
              Material(
                color: const Color(0xFFDC2626),
                borderRadius: BorderRadius.circular(10),
                child: InkWell(
                  key: const Key('rdai_duplex_hangup'),
                  borderRadius: BorderRadius.circular(10),
                  onTap: () {
                    HapticFeedback.mediumImpact();
                    unawaited(_ai.stopDuplexCall());
                  },
                  child: const SizedBox(
                    width: 46,
                    height: 46,
                    child: Icon(Icons.call_end_rounded,
                        color: Colors.white, size: 21),
                  ),
                ),
              ),
            ],
          );
        }

        if (!_textInputMode) {
          // WeChat-Style Voice-First Bar: 0ms instant push-to-talk via raw Listener + 1-tap Hands-Free Call
          return Row(
            children: [
              Material(
                color: btnSurface,
                borderRadius: BorderRadius.circular(10),
                child: InkWell(
                  key: const Key('rdai_switch_to_text'),
                  borderRadius: BorderRadius.circular(10),
                  onTap: _enterTextInputMode,
                  child: Container(
                    width: 46,
                    height: 46,
                    decoration: BoxDecoration(
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(color: btnBorder),
                    ),
                    child: Icon(Icons.keyboard_alt_outlined,
                        color: iconColor, size: 21),
                  ),
                ),
              ),
              const SizedBox(width: 8),
              Expanded(
                child: Listener(
                  key: const Key('rdai_hold_to_talk'),
                  behavior: HitTestBehavior.opaque,
                  onPointerDown: _onPttPointerDown,
                  onPointerMove: _onPttPointerMove,
                  onPointerUp: _onPttPointerUp,
                  onPointerCancel: _onPttPointerCancel,
                  child: AnimatedContainer(
                    duration: const Duration(milliseconds: 90),
                    height: 46,
                    decoration: BoxDecoration(
                      color: rec
                          ? (cancel
                              ? const Color(0xFFDC2626)
                              : const Color(0xFF16A34A))
                          : btnSurface,
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: rec
                            ? Colors.transparent
                            : _kRdAccent.withOpacity(0.55),
                        width: 1.0,
                      ),
                    ),
                    child: Row(
                      mainAxisAlignment: MainAxisAlignment.center,
                      children: [
                        Icon(
                          rec
                              ? (cancel
                                  ? Icons.undo_rounded
                                  : Icons.graphic_eq_rounded)
                              : Icons.mic_rounded,
                          color: rec ? Colors.white : _kRdAccent,
                          size: 20,
                        ),
                        const SizedBox(width: 7),
                        Text(
                          rec
                              ? (cancel ? '松开 取消' : '松开 结束')
                              : '按住 说话',
                          style: TextStyle(
                            color: rec ? Colors.white : textColor,
                            fontSize: 15,
                            fontWeight: FontWeight.w600,
                            letterSpacing: 0.4,
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
              ),
              const SizedBox(width: 8),
              Material(
                color: run ? const Color(0xFFDC2626) : const Color(0xFF16A34A),
                borderRadius: BorderRadius.circular(10),
                child: InkWell(
                  key: const Key('rdai_duplex_toggle'),
                  borderRadius: BorderRadius.circular(10),
                  onTap: () {
                    HapticFeedback.mediumImpact();
                    if (run) {
                      _ai.sendStop();
                    } else {
                      unawaited(_ai.startDuplexCall());
                    }
                  },
                  child: SizedBox(
                    width: 46,
                    height: 46,
                    child: Icon(
                      run ? Icons.stop_rounded : Icons.call_rounded,
                      color: Colors.white,
                      size: 21,
                    ),
                  ),
                ),
              ),
            ],
          );
        }

        // Text Input Mode (clears Android FLAG_ALT_FOCUSABLE_IM via onSoftKeyboardToggle!)
        return Row(
          children: [
            Material(
              color: btnSurface,
              borderRadius: BorderRadius.circular(10),
              child: InkWell(
                key: const Key('rdai_switch_to_voice'),
                borderRadius: BorderRadius.circular(10),
                onTap: () => _exitTextInputMode(switchToVoice: true),
                child: Container(
                  width: 44,
                  height: 44,
                  decoration: BoxDecoration(
                    borderRadius: BorderRadius.circular(10),
                    border: Border.all(color: btnBorder),
                  ),
                  child: const Icon(Icons.mic_rounded,
                      color: _kRdAccent, size: 21),
                ),
              ),
            ),
            const SizedBox(width: 8),
            Expanded(
              child: SizedBox(
                height: 44,
                child: TextField(
                  key: const Key('rdai_text_input'),
                  controller: _textCtrl,
                  focusNode: _textFocus,
                  onTap: _ensureTextKeyboardShown,
                  style: TextStyle(color: textColor, fontSize: 14),
                  textInputAction: TextInputAction.send,
                  onSubmitted: (_) => _submitText(),
                  decoration: InputDecoration(
                    hintText: '输入指令给 AI...',
                    hintStyle: TextStyle(
                        color: isDark ? Colors.white38 : Colors.black38,
                        fontSize: 13.5),
                    filled: true,
                    fillColor: btnSurface,
                    contentPadding:
                        const EdgeInsets.symmetric(horizontal: 12, vertical: 0),
                    border: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(10),
                      borderSide: BorderSide(color: btnBorder),
                    ),
                    enabledBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(10),
                      borderSide: BorderSide(color: btnBorder),
                    ),
                    focusedBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(10),
                      borderSide:
                          const BorderSide(color: _kRdAccent, width: 1.4),
                    ),
                  ),
                ),
              ),
            ),
            const SizedBox(width: 8),
            Material(
              color: run ? const Color(0xFFDC2626) : _kRdAccent,
              borderRadius: BorderRadius.circular(10),
              child: InkWell(
                borderRadius: BorderRadius.circular(10),
                onTap: run ? _ai.sendStop : _submitText,
                child: SizedBox(
                  width: 44,
                  height: 44,
                  child: Icon(
                    run ? Icons.stop_rounded : Icons.arrow_upward_rounded,
                    color: Colors.white,
                    size: 21,
                  ),
                ),
              ),
            ),
          ],
        );
      }),
    );
  }
}
