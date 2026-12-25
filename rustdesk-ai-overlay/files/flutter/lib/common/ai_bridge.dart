import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:get/get.dart';
import 'package:http/http.dart' as http;

/// Encrypted AI Voice & Desktop Control tunnel layered over RustDesk's
/// native ChatMessage channel (zero extra ports, works over P2P and Relay).
class AiBridge {
  AiBridge._();
  static final AiBridge instance = AiBridge._();

  static const String reqPrefix = '__RDAI__:';
  static const String evtPrefix = '__RDAI_EVT__:';
  static const int _chunkChars = 16384;

  static const MethodChannel _audioChannel =
      MethodChannel('com.carriez.flutter_hbb/ai_audio');
  static const EventChannel _audioStreamChannel =
      EventChannel('com.carriez.flutter_hbb/ai_audio_stream');

  static bool isProtocolMessage(String text) {
    return text.startsWith(reqPrefix) || text.startsWith(evtPrefix);
  }

  // ==================== Client State (Mobile / Controller) ====================
  final RxBool panelOpen = false.obs;
  final RxBool hostReady = false.obs;
  final RxBool isRecording = false.obs;
  final RxBool recordCancelling = false.obs;
  final RxInt recordSeconds = 0.obs;
  final RxDouble recordLevel = 0.0.obs; // 0.0..1.0 real mic amplitude
  final RxBool duplexCallActive = false.obs;
  final RxString duplexMode = 'precision'.obs; // 'precision' (35B直连, default) | 'duplex' (MiniCPM-o)
  final RxBool isAiSpeaking = false.obs;
  final RxString toastNotice = ''.obs;
  final RxBool isSending = false.obs;
  final RxBool isRunning = false.obs;
  final RxBool ttsEnabled = false.obs;
  // Default brain MUST remain 'local' (Qwen4 35B on AMD 395)
  final RxString brainMode = 'local'.obs;
  final RxString asrModel = 'qwen3-asr-1.7b'.obs;
  final RxString statusHint = '就绪'.obs;
  final RxString lastReply = ''.obs;
  final RxBool showFloatingReply = false.obs;
  final RxList<AiFeedItem> feed = <AiFeedItem>[].obs;
  final Rxn<Map<String, dynamic>> pendingConfirm = Rxn<Map<String, dynamic>>();
  final Rxn<Map<String, dynamic>> pendingClarify = Rxn<Map<String, dynamic>>();
  final RxBool localHubOnline = false.obs;
  final RxString localPrimaryModel = '未配置'.obs;
  final RxString localTurnLabel = 'Smart Turn v3.2'.obs;
  final RxString localOcrLabel = 'PP-OCRv6 Small'.obs;
  final RxString localAsrLabel = 'SenseVoice 0.23B'.obs;
  final RxBool privacyScreenOn = false.obs;
  final RxBool opsBusy = false.obs;
  final RxMap<String, dynamic> hostTelemetry = <String, dynamic>{}.obs;
  final Map<String, Completer<Map<String, dynamic>>> _rpcPending = {};
  int _rpcSeq = 0;

  void Function(String msg)? _clientSender;
  String? _activeSessionKey;
  Timer? _recordTimer;
  Timer? _ampTimer;
  Timer? _toastTimer;
  Timer? _floatingReplyTimer;
  StreamSubscription<dynamic>? _duplexSub;
  bool _startingRecord = false;
  bool _pendingStopAfterStart = false;

  void showNotice(String msg) {
    _toastTimer?.cancel();
    toastNotice.value = msg;
    _toastTimer = Timer(const Duration(seconds: 3), () {
      if (toastNotice.value == msg) toastNotice.value = '';
    });
  }

  void attachClientSession(String sessionKey, void Function(String msg) sender) {
    _activeSessionKey = sessionKey;
    _clientSender = sender;
    hostReady.value = false;
    isRecording.value = false;
    recordCancelling.value = false;
    recordSeconds.value = 0;
    isSending.value = false;
    isRunning.value = false;
    showFloatingReply.value = false;
    pendingConfirm.value = null;
    pendingClarify.value = null;
    duplexCallActive.value = false;
    isAiSpeaking.value = false;
    statusHint.value = '正在连接 AI 宿主...';
    sendPing();
  }

  void detachClientSession(String sessionKey) {
    if (_activeSessionKey != sessionKey) return;
    _activeSessionKey = null;
    _clientSender = null;
    _recordTimer?.cancel();
    _ampTimer?.cancel();
    _toastTimer?.cancel();
    _floatingReplyTimer?.cancel();
    if (duplexCallActive.value) {
      unawaited(stopDuplexCall());
    }
    if (isRecording.value) {
      cancelVoiceRecord();
    }
    stopSpeak();
  }

  void _sendReq(Map<String, dynamic> payload) {
    final sender = _clientSender;
    if (sender == null) return;
    sender('$reqPrefix${jsonEncode(payload)}');
  }

  Future<Map<String, dynamic>> _sendRpc(
    Map<String, dynamic> payload, {
    Duration timeout = const Duration(seconds: 10),
  }) async {
    final sender = _clientSender;
    if (sender == null) {
      throw StateError('未连接到远程主机');
    }
    final reqId = 'rpc_${DateTime.now().millisecondsSinceEpoch}_${++_rpcSeq}';
    final comp = Completer<Map<String, dynamic>>();
    _rpcPending[reqId] = comp;
    _sendReq({...payload, 'req_id': reqId});
    try {
      return await comp.future.timeout(timeout);
    } on TimeoutException {
      _rpcPending.remove(reqId);
      throw TimeoutException('主机响应超时（请确认电脑端已升级至 v2.2.0-ai1 且 AI 中枢在线）');
    }
  }

  void _updateLocalRuntimeSummary(Map<String, dynamic> data) {
    try {
      final ocr = data['ocr'] ?? data['local_ocr'];
      if (ocr is Map && (ocr['engine'] ?? '').toString().isNotEmpty) {
        final e = ocr['engine'].toString();
        localOcrLabel.value =
            e.contains('PP-OCRv6') ? 'PP-OCRv6 Small' : e.split('(').first.trim();
      }
      final asr = data['asr'];
      if (asr is Map && (asr['engine'] ?? '').toString().isNotEmpty) {
        final e = asr['engine'].toString();
        localAsrLabel.value = e.split('(').first.trim();
      }
      final cfg = data['config'];
      if (cfg is Map) {
        final m = (cfg['local_llm_model'] ?? '').toString().trim();
        localPrimaryModel.value = m.isNotEmpty ? m : '待配置主大脑';
      }
    } catch (_) {}
  }

  /// Auto-ensure local SorDesk AI Hub is running on Linux or Windows desktop (single-app experience!).
  Future<bool> ensureLocalHubRunning() async {
    try {
      final resp = await http
          .get(Uri.parse('$_hubBaseUrl/api/status'), headers: _hubHeaders())
          .timeout(const Duration(seconds: 2));
      if (resp.statusCode == 200) {
        localHubOnline.value = true;
        try {
          _updateLocalRuntimeSummary(
              jsonDecode(resp.body) as Map<String, dynamic>);
        } catch (_) {}
        return true;
      }
    } catch (_) {}

    if (Platform.isLinux) {
      try {
        final r = await Process.run(
          'systemctl',
          ['--user', 'start', 'recommend-hub.service'],
        ).timeout(const Duration(seconds: 4));
        if (r.exitCode == 0) {
          await Future.delayed(const Duration(milliseconds: 1200));
        }
      } catch (_) {}
    } else if (Platform.isWindows) {
      final exeDir = File(Platform.resolvedExecutable).parent.path;
      final localApp = Platform.environment['LOCALAPPDATA'] ?? '';
      final hubRoots = <String>[
        '$exeDir\\hub',
        exeDir,
        if (localApp.isNotEmpty) '$localApp\\SorDeskAI\\hub',
        if (localApp.isNotEmpty) '$localApp\\RecommendAI\\hub',
      ];
      for (final root in hubRoots) {
        final rustHub = File('$root\\sordesk-hub.exe');
        if (rustHub.existsSync()) {
          try {
            await Process.start(
              rustHub.path,
              const [],
              workingDirectory: root,
              mode: ProcessStartMode.detached,
            );
            await Future.delayed(const Duration(milliseconds: 600));
            break;
          } catch (_) {}
        }
        final pyw = File('$root\\python\\pythonw.exe');
        final py = File('$root\\.venv\\Scripts\\pythonw.exe');
        final launcher = pyw.existsSync()
            ? pyw.path
            : (py.existsSync() ? py.path : '');
        if (launcher.isNotEmpty) {
          try {
            await Process.start(
              launcher,
              ['-m', 'app.run_dual'],
              workingDirectory: root,
              mode: ProcessStartMode.detached,
            );
            await Future.delayed(const Duration(milliseconds: 1800));
            break;
          } catch (_) {}
        }
      }
    }
    try {
      final resp = await http
          .get(Uri.parse('$_hubBaseUrl/api/status'), headers: _hubHeaders())
          .timeout(const Duration(seconds: 2));
      localHubOnline.value = resp.statusCode == 200;
      if (localHubOnline.value) {
        try {
          _updateLocalRuntimeSummary(
              jsonDecode(resp.body) as Map<String, dynamic>);
        } catch (_) {}
      }
      return localHubOnline.value;
    } catch (_) {}
    localHubOnline.value = false;
    return false;
  }

  /// Run instant host quick-ops action over encrypted __RDAI__ RPC (0-LLM, <50ms):
  /// `telemetry` | `privacy_toggle` | `privacy_on` | `privacy_off` | `lock_screen` | `portal_reauth` | `virtual_display_status`
  Future<Map<String, dynamic>> runHostOpsAction(String action) async {
    if (opsBusy.value) {
      return {'ok': false, 'error': '操作进行中'};
    }
    opsBusy.value = true;
    try {
      final res = await _sendRpc(
        {'op': 'ops_action', 'action': action},
        timeout: const Duration(seconds: 8),
      );
      if (action == 'telemetry') {
        if (res['ok'] == true) {
          hostTelemetry.assignAll(res);
          if (res['privacy'] is Map) {
            privacyScreenOn.value = res['privacy']['enabled'] == true;
          }
          final summary = (res['summary'] ?? '').toString().trim();
          if (summary.isNotEmpty) {
            _appendFeed(AiFeedItem(kind: 'assistant', text: summary, tag: '极速运维'));
          }
        } else {
          showNotice((res['error'] ?? '获取主机状态失败').toString());
        }
      } else if (action.startsWith('privacy_')) {
        if (res['ok'] == true) {
          privacyScreenOn.value = res['enabled'] == true;
          showNotice((res['message'] ?? (privacyScreenOn.value ? '已开启隐私屏' : '已关闭隐私屏')).toString());
        } else {
          showNotice((res['error'] ?? '隐私屏切换失败').toString());
        }
      } else {
        final msg = (res['message'] ?? res['error'] ?? (res['ok'] == true ? '已执行' : '操作失败')).toString();
        showNotice(msg);
      }
      return res;
    } catch (e) {
      showNotice('主机运维指令失败: $e');
      return {'ok': false, 'error': '$e'};
    } finally {
      opsBusy.value = false;
    }
  }

  /// Fetch unified host settings + built-in base status (Single Source of Truth = Controlled Host).
  Future<Map<String, dynamic>> fetchHostSettings({
    required bool isRemoteClient,
  }) async {
    if (isRemoteClient) {
      return await _sendRpc({'op': 'get_settings'});
    }
    return await _fetchLocalHostSettingsDirect();
  }

  /// Save host settings patch directly on controlled host and refresh status.
  Future<Map<String, dynamic>> saveHostSettings(
    Map<String, dynamic> patch, {
    required bool isRemoteClient,
  }) async {
    if (isRemoteClient) {
      return await _sendRpc({'op': 'save_settings', 'patch': patch});
    }
    return await _saveLocalHostSettingsDirect(patch);
  }

  /// Run live connectivity test on controlled host (`llm` | `asr` | `gui` | `ocr` | `all`).
  Future<Map<String, dynamic>> testHostSettings(
    Map<String, dynamic> req, {
    required bool isRemoteClient,
  }) async {
    if (isRemoteClient) {
      return await _sendRpc(
        {'op': 'test_settings', ...req},
        timeout: const Duration(seconds: 12),
      );
    }
    return await _testLocalHostSettingsDirect(req);
  }

  Future<Map<String, dynamic>> _fetchLocalHostSettingsDirect() async {
    final stResp = await http
        .get(Uri.parse('$_hubBaseUrl/api/status'), headers: _hubHeaders())
        .timeout(const Duration(seconds: 4));
    if (stResp.statusCode != 200) {
      throw StateError('无法连接本机 AI 中枢 (${stResp.statusCode})');
    }
    final st = jsonDecode(stResp.body) as Map<String, dynamic>;
    localHubOnline.value = true;
    _updateLocalRuntimeSummary(st);
    Map<String, dynamic> presets = {};
    try {
      final prResp = await http
          .get(Uri.parse('$_hubBaseUrl/api/providers/presets'),
              headers: _hubHeaders())
          .timeout(const Duration(seconds: 3));
      if (prResp.statusCode == 200) {
        presets = jsonDecode(prResp.body) as Map<String, dynamic>;
      }
    } catch (_) {}
    return {
      'ok': true,
      'config': st['config'] ?? {},
      'local_llm': st['local_llm'] ?? {},
      'local_ocr': st['local_ocr'] ?? {},
      'asr': st['asr'] ?? {},
      'gui_grounder': st['gui_grounder'] ?? {},
      'turn_detector': st['turn_detector'] ?? {},
      'workspace': st['workspace'] ?? {},
      'presets': presets,
    };
  }

  Future<Map<String, dynamic>> _saveLocalHostSettingsDirect(
      Map<String, dynamic> patch) async {
    final resp = await http
        .post(
          Uri.parse('$_hubBaseUrl/api/settings'),
          headers: _hubHeaders(jsonContent: true),
          body: jsonEncode(patch),
        )
        .timeout(const Duration(seconds: 6));
    if (resp.statusCode != 200) {
      return {'ok': false, 'error': '保存失败 (${resp.statusCode}): ${resp.body}'};
    }
    final fresh = await _fetchLocalHostSettingsDirect();
    return {...fresh, 'saved': true};
  }

  Future<Map<String, dynamic>> _testLocalHostSettingsDirect(
      Map<String, dynamic> req) async {
    final resp = await http
        .post(
          Uri.parse('$_hubBaseUrl/api/settings/test'),
          headers: _hubHeaders(jsonContent: true),
          body: jsonEncode(req),
        )
        .timeout(const Duration(seconds: 10));
    if (resp.statusCode != 200) {
      return {'ok': false, 'detail': '测速接口异常 (${resp.statusCode})'};
    }
    return jsonDecode(resp.body) as Map<String, dynamic>;
  }

  void sendPing() {
    _sendReq({'op': 'ping', 'ts': DateTime.now().millisecondsSinceEpoch});
  }

  void sendTextTask(String text) {
    final trimmed = text.trim();
    if (trimmed.isEmpty) return;
    showFloatingReply.value = false;
    _appendFeed(AiFeedItem(kind: 'user', text: trimmed, tag: ''));
    isRunning.value = true;
    statusHint.value = '${_brainLabel(brainMode.value)} 思考中...';
    _sendReq({
      'op': 'task',
      'brain': brainMode.value,
      'text': trimmed,
    });
  }

  void sendStop() {
    isRunning.value = false;
    statusHint.value = '已停止';
    _sendReq({'op': 'stop'});
    stopSpeak();
  }

  void sendReset() {
    feed.clear();
    lastReply.value = '';
    showFloatingReply.value = false;
    pendingConfirm.value = null;
    statusHint.value = '已开启新对话';
    _sendReq({'op': 'reset'});
  }

  void sendConfirm(String confirmId, bool approved) {
    pendingConfirm.value = null;
    _sendReq({
      'op': 'confirm',
      'confirm_id': confirmId,
      'approved': approved,
    });
  }

  void sendClarifyReply(String answer) {
    final c = pendingClarify.value;
    final cid = (c?['clarify_id'] ?? '').toString();
    final trimmed = answer.trim();
    if (trimmed.isEmpty) return;
    pendingClarify.value = null;
    _appendFeed(AiFeedItem(kind: 'user', text: trimmed, tag: ''));
    isRunning.value = true;
    statusHint.value = '已收到确认，继续执行...';
    _sendReq({
      'op': 'clarify_reply',
      'clarify_id': cid,
      'answer': trimmed,
    });
  }

  Future<bool> startDuplexCall() async {
    if (duplexCallActive.value) return true;
    if (isRecording.value) await cancelVoiceRecord();
    stopSpeak();
    showFloatingReply.value = false;
    try {
      final res = await _audioChannel.invokeMethod<dynamic>('startDuplexStream');
      if (res is Map && res['ok'] == true) {
        duplexCallActive.value = true;
        recordLevel.value = 0.05;
        statusHint.value = duplexMode.value == 'duplex'
            ? '全双工连麦中 (Omni) · 直接说话，随时可打断'
            : '免提直连中 (35B) · 直接说话，随时可打断';
        _sendReq({
          'op': 'stream_start',
          'mode': duplexMode.value,
          'brain': brainMode.value,
        });
        try {
          await _duplexSub?.cancel();
        } catch (_) {}
        _duplexSub = _audioStreamChannel.receiveBroadcastStream().listen(
          (dynamic evt) {
            if (!duplexCallActive.value || evt is! Map) return;
            final lvl = evt['level'];
            if (lvl is num) {
              recordLevel.value = lvl.toDouble().clamp(0.04, 1.0);
            }
            final raw = evt['pcm'];
            if (raw is Uint8List && raw.isNotEmpty) {
              _sendReq({
                'op': 'pcm_frame',
                'data': base64Encode(raw),
              });
            }
          },
          onError: (Object err) {
            debugPrint('[AiBridge] duplex stream err: $err');
          },
        );
        return true;
      }
      if (res is Map && res['need_permission'] == true) {
        showNotice(res['granted'] == true ? '已获麦克风权限，请再点一次通话' : '请授予麦克风权限');
        return false;
      }
      showNotice('连续通话启动失败');
    } catch (e) {
      debugPrint('[AiBridge] startDuplexCall err: $e');
      showNotice('连续通话通道异常');
    }
    return false;
  }

  Future<void> stopDuplexCall() async {
    final wasActive = duplexCallActive.value;
    duplexCallActive.value = false;
    isAiSpeaking.value = false;
    isRunning.value = false;
    recordLevel.value = 0.0;
    if (wasActive) {
      _sendReq({'op': 'stream_stop'});
      statusHint.value = '已结束实时通话';
      showNotice('已挂断通话');
    }
    try {
      await _duplexSub?.cancel();
    } catch (_) {}
    _duplexSub = null;
    try {
      await _audioChannel.invokeMethod('stopDuplexStream');
    } catch (_) {}
    try {
      await _audioChannel.invokeMethod('stopPlayback');
    } catch (_) {}
  }

  void switchDuplexMode(String nextMode) {
    duplexMode.value = nextMode;
    if (duplexCallActive.value) {
      statusHint.value = nextMode == 'duplex'
          ? '全双工连麦中 (Omni) · 直接说话，随时可打断'
          : '免提直连中 (35B) · 直接说话，随时可打断';
      _sendReq({
        'op': 'stream_start',
        'mode': nextMode,
        'brain': brainMode.value,
      });
    }
  }

  void bargeInInterrupt() {
    isAiSpeaking.value = false;
    isRunning.value = false;
    try {
      _audioChannel.invokeMethod('stopPlayback');
    } catch (_) {}
    stopSpeak();
    _sendReq({'op': 'barge_in'});
    statusHint.value = '已打断，等待你的指令...';
  }

  void dismissFloatingReply() {
    _floatingReplyTimer?.cancel();
    showFloatingReply.value = false;
  }

  void _triggerFloatingReply() {
    if (panelOpen.value) return;
    _floatingReplyTimer?.cancel();
    showFloatingReply.value = true;
    _floatingReplyTimer = Timer(const Duration(seconds: 7), () {
      showFloatingReply.value = false;
    });
  }

  Future<bool> startVoiceRecord() async {
    if (isRecording.value || _startingRecord) return true;
    _startingRecord = true;
    _pendingStopAfterStart = false;
    stopSpeak();
    showFloatingReply.value = false;
    recordCancelling.value = false;
    recordLevel.value = 0.0;
    try {
      final res = await _audioChannel.invokeMethod<dynamic>('startRecord');
      _startingRecord = false;
      if (res is Map) {
        if (res['ok'] == true) {
          isRecording.value = true;
          recordSeconds.value = 0;
          _recordTimer?.cancel();
          _recordTimer = Timer.periodic(const Duration(seconds: 1), (_) {
            recordSeconds.value += 1;
          });
          _ampTimer?.cancel();
          _ampTimer = Timer.periodic(const Duration(milliseconds: 90), (_) async {
            if (!isRecording.value) return;
            try {
              final rawAmp = await _audioChannel.invokeMethod<dynamic>('getAmplitude');
              final amp = (rawAmp is num) ? rawAmp.toDouble() : 0.0;
              // Normalize 0..16000 to 0.0..1.0 smoothly
              recordLevel.value = (amp / 12000.0).clamp(0.05, 1.0);
            } catch (_) {}
          });
          statusHint.value = '正在聆听...';
          // If user released finger while MediaRecorder was still starting up, stop cleanly now!
          if (_pendingStopAfterStart) {
            _pendingStopAfterStart = false;
            unawaited(stopVoiceRecordAndSend());
          }
          return true;
        }
        if (res['need_permission'] == true) {
          final granted = res['granted'] == true;
          final msg = granted ? '已获麦克风权限，请按住说话' : '请授予麦克风权限';
          statusHint.value = msg;
          showNotice(msg);
          return false;
        }
        statusHint.value = '录音启动失败';
        showNotice('录音启动失败: ${res['error'] ?? ''}');
      }
    } catch (e) {
      _startingRecord = false;
      statusHint.value = '录音通道异常';
      showNotice('录音通道异常');
      debugPrint('[AiBridge] startRecord err: $e');
    }
    return false;
  }

  Future<void> stopVoiceRecordAndSend() async {
    if (_startingRecord && !isRecording.value) {
      // User lifted finger before startRecord finished returning -> defer stop safely!
      _pendingStopAfterStart = true;
      return;
    }
    _recordTimer?.cancel();
    _ampTimer?.cancel();
    recordLevel.value = 0.0;
    if (!isRecording.value) return;
    final shouldCancel = recordCancelling.value;
    recordCancelling.value = false;
    if (shouldCancel) {
      await cancelVoiceRecord();
      return;
    }
    isRecording.value = false;
    try {
      final res = await _audioChannel.invokeMethod<dynamic>('stopRecord');
      if (res is! Map || res['ok'] != true) {
        final err = (res is Map ? res['error'] : null)?.toString() ?? 'too_short';
        final msg = err == 'too_short' ? '按住时间太短，请按住说话' : '录音失败 ($err)';
        statusHint.value = msg;
        showNotice(msg);
        return;
      }
      final dynamic raw = res['bytes'];
      final Uint8List bytes = raw is Uint8List
          ? raw
          : Uint8List.fromList(List<int>.from(raw as List));
      final ext = (res['ext'] ?? '.m4a').toString();
      if (bytes.length < 300) {
        statusHint.value = '录音内容过短';
        showNotice('按住时间太短，请按住说话');
        return;
      }
      await _sendAudioChunks(bytes, ext);
    } catch (e) {
      statusHint.value = '发送语音失败';
      showNotice('发送语音失败: $e');
      isSending.value = false;
      debugPrint('[AiBridge] stopRecord err: $e');
    }
  }

  Future<void> cancelVoiceRecord() async {
    _startingRecord = false;
    _pendingStopAfterStart = false;
    _recordTimer?.cancel();
    _ampTimer?.cancel();
    recordLevel.value = 0.0;
    isRecording.value = false;
    recordCancelling.value = false;
    recordSeconds.value = 0;
    try {
      await _audioChannel.invokeMethod('cancelRecord');
    } catch (_) {}
    statusHint.value = '已取消录音';
    showNotice('已取消发送');
  }

  Future<void> _sendAudioChunks(Uint8List bytes, String ext) async {
    final sender = _clientSender;
    if (sender == null) {
      statusHint.value = '未连接到远程主机';
      showNotice('未连接到远程主机');
      return;
    }
    isSending.value = true;
    statusHint.value = '正在发送并识别语音...';
    final b64 = base64Encode(bytes);
    final reqId = 'v_${DateTime.now().millisecondsSinceEpoch}';
    final total = (b64.length + _chunkChars - 1) ~/ _chunkChars;
    for (int i = 0; i < total; i++) {
      final start = i * _chunkChars;
      final end =
          (start + _chunkChars < b64.length) ? start + _chunkChars : b64.length;
      _sendReq({
        'op': 'voice_chunk',
        'id': reqId,
        'idx': i,
        'total': total,
        'data': b64.substring(start, end),
      });
      if (total > 1) {
        await Future.delayed(const Duration(milliseconds: 6));
      }
    }
    _sendReq({
      'op': 'voice_end',
      'id': reqId,
      'total': total,
      'ext': ext,
      'brain': brainMode.value,
    });
    isSending.value = false;
    isRunning.value = true;
    statusHint.value = '语音识别中...';
  }

  Future<void> speak(String text) async {
    if (!ttsEnabled.value || text.trim().isEmpty) return;
    try {
      await _audioChannel.invokeMethod('speak', {'text': text.trim()});
    } catch (_) {}
  }

  Future<void> stopSpeak() async {
    try {
      await _audioChannel.invokeMethod('stopSpeak');
    } catch (_) {}
  }

  void _appendFeed(AiFeedItem item) {
    feed.add(item);
    if (feed.length > 60) {
      feed.removeRange(0, feed.length - 60);
    }
  }

  final Set<String> _seenEvtIds = <String>{};
  final List<String> _seenEvtOrder = <String>[];

  bool _isDuplicateEvent(Map<String, dynamic> evt) {
    final eid = (evt['evt_id'] ?? '').toString();
    if (eid.isEmpty) return false;
    if (_seenEvtIds.contains(eid)) return true;
    _seenEvtIds.add(eid);
    _seenEvtOrder.add(eid);
    if (_seenEvtOrder.length > 128) {
      final oldest = _seenEvtOrder.removeAt(0);
      _seenEvtIds.remove(oldest);
    }
    return false;
  }

  void _handleClientEvent(Map<String, dynamic> evt) {
    if (_isDuplicateEvent(evt)) return;
    final type = (evt['type'] ?? '').toString();
    if (type == 'settings_data' ||
        type == 'settings_saved' ||
        type == 'settings_test_result' ||
        type == 'ops_result') {
      final rid = (evt['req_id'] ?? '').toString();
      final comp = _rpcPending.remove(rid);
      if (comp != null && !comp.isCompleted) {
        comp.complete(evt);
      }
      return;
    }
    if (type == 'pong') {
      hostReady.value = evt['hub_ok'] == true;
      final asr = (evt['asr'] ?? '').toString();
      if (asr.isNotEmpty) asrModel.value = asr;
      statusHint.value = hostReady.value ? '已就绪' : '宿主 AI 未启动';
      return;
    }
    if (type == 'transcript') {
      final text = (evt['text'] ?? '').toString().trim();
      if (text.isNotEmpty) {
        _appendFeed(AiFeedItem(kind: 'user', text: text, tag: 'voice'));
        statusHint.value = '${_brainLabel(brainMode.value)} 思考中...';
      } else {
        isRunning.value = false;
        statusHint.value = '未听清，请再说一次';
        showNotice('未识别到清晰语音，请靠近麦克风重试');
      }
      return;
    }
    if (type == 'task_start') {
      isRunning.value = true;
      final bm = (evt['brain_mode'] ?? brainMode.value).toString();
      statusHint.value = '${_brainLabel(bm)} 思考中...';
      return;
    }
    if (type == 'step') {
      final rawDetail =
          (evt['thought'] ?? evt['detail'] ?? evt['summary'] ?? '')
              .toString()
              .trim();
      final action = (evt['action'] ?? evt['tool'] ?? '').toString().trim();
      final humanText =
          rawDetail.isNotEmpty ? rawDetail : _friendlyActionLabel(action);
      if (humanText.isNotEmpty) {
        statusHint.value =
            humanText.length > 32 ? '${humanText.substring(0, 32)}...' : humanText;
      }
      return;
    }
    if (type == 'confirm_required') {
      pendingConfirm.value = evt;
      panelOpen.value = true;
      statusHint.value = '等待确认敏感操作';
      return;
    }
    if (type == 'ask_user') {
      pendingClarify.value = evt;
      panelOpen.value = true;
      final q = (evt['question'] ?? '请补充确认细节').toString().trim();
      _appendFeed(AiFeedItem(kind: 'assistant', text: q, tag: '追问'));
      statusHint.value = '等待你的确认...';
      return;
    }
    if (type == 'tts_chunk') {
      // Voice reply disabled in v2.1 (text + desktop visual feedback only)
      return;
    }
    if (type == 'tts_stop' || type == 'barge_in_ack') {
      isAiSpeaking.value = false;
      if (type == 'barge_in_ack') {
        statusHint.value = '已检测到插话，正在聆听...';
      }
      return;
    }
    if (type == 'tts_done') {
      isAiSpeaking.value = false;
      return;
    }
    if (type == 'turn_end') {
      statusHint.value = '语音识别中...';
      return;
    }
    if (type == 'task_done') {
      isRunning.value = false;
      pendingConfirm.value = null;
      pendingClarify.value = null;
      final reply = (evt['reply'] ?? evt['summary'] ?? evt['message'] ?? '')
          .toString()
          .trim();
      final brainTag =
          _shortBrainTag((evt['brain'] ?? evt['brain_mode'] ?? brainMode.value).toString());
      statusHint.value = duplexCallActive.value ? '免提连麦中 · 可继续说话' : '已就绪';
      if (reply.isNotEmpty) {
        lastReply.value = reply;
        _appendFeed(AiFeedItem(kind: 'assistant', text: reply, tag: brainTag));
        _triggerFloatingReply();
      }
      return;
    }
    if (type == 'task_stopped') {
      isRunning.value = false;
      pendingConfirm.value = null;
      statusHint.value = '已停止';
      return;
    }
    if (type == 'task_error' || type == 'error') {
      isRunning.value = false;
      pendingConfirm.value = null;
      final err = (evt['error'] ?? evt['detail'] ?? '执行出错').toString();
      _appendFeed(AiFeedItem(kind: 'error', text: err, tag: ''));
      statusHint.value = '执行失败';
      return;
    }
  }

  static String _shortBrainTag(String raw) {
    final s = raw.toLowerCase();
    if (s.contains('gpt') || s.contains('openai')) return '云端';
    if (s.contains('gemini')) return 'Gemini';
    if (s.contains('hybrid')) return '智能混合';
    if (s.contains('极速')) return '极速';
    return '主大脑';
  }

  static String _friendlyActionLabel(String action) {
    switch (action) {
      case 'system_brief':
        return '正在查看电脑状态...';
      case 'open_vscode':
        return '正在打开 VSCode...';
      case 'open_app':
        return '正在启动应用...';
      case 'browser_tabs':
      case 'browser_open':
      case 'browser_switch_tab':
      case 'browser_snapshot':
      case 'browser_click_text':
      case 'browser_send_text':
        return '正在操作浏览器...';
      case 'desktop_ocr_click':
      case 'desktop_click':
        return '正在点击屏幕目标...';
      case 'desktop_ocr_click_and_type':
      case 'desktop_click_and_type':
      case 'desktop_type':
        return '正在输入文字...';
      case 'desktop_hotkey':
        return '正在执行快捷键...';
      case 'desktop_scroll':
      case 'desktop_scroll_find':
        return '正在滚动查找目标...';
      case 'desktop_video_seek':
        return '正在精准跳转视频进度...';
      case 'app_search':
        return '正在应用内搜索...';
      case 'enable_desktop_control':
        return '正在唤起桌面控屏授权...';
      case 'run_shell':
        return '正在查询系统信息...';
      case 'wait':
        return '等待界面响应...';
      case 'done':
      case '':
        return '';
      default:
        return 'AI 执行中...';
    }
  }

  static String _brainLabel(String mode) {
    switch (mode) {
      case 'openai':
        return '备用云端';
      case 'hybrid':
        return '智能混合';
      case 'gemini':
        return 'Gemini';
      case 'local':
      default:
        return '主大脑';
    }
  }

  // ==================== Host Bridge (Linux Controlled Side) ====================
  final Map<String, _AudioAssembler> _assemblers = {};
  final Map<int, void Function(String)> _hostSenders = {};
  int? _activeHostConnId;
  WebSocket? _hubWs;
  WebSocket? _voiceWs;
  bool _wsConnecting = false;
  bool _voiceWsConnecting = false;
  String? _cachedToken;

  String get _hubBaseUrl {
    final env = Platform.environment['RUSTDESK_AI_HUB_URL'];
    if (env != null && env.trim().isNotEmpty) {
      return env.trim().replaceAll(RegExp(r'/$'), '');
    }
    return 'http://127.0.0.1:8770';
  }

  Map<String, String> _hubHeaders({bool jsonContent = false}) {
    final h = <String, String>{};
    if (jsonContent) h['Content-Type'] = 'application/json';
    final tok = _loadAuthToken();
    if (tok != null && tok.isNotEmpty) {
      h['X-Auth-Token'] = tok;
    }
    return h;
  }

  String? _loadAuthToken() {
    if (_cachedToken != null) return _cachedToken;
    final home = Platform.environment['HOME'] ?? Platform.environment['USERPROFILE'] ?? '';
    final localApp = Platform.environment['LOCALAPPDATA'] ?? '';
    final exeDir = File(Platform.resolvedExecutable).parent.path;
    final candidates = [
      Platform.environment['RUSTDESK_AI_TOKEN_FILE'] ?? '',
      if (localApp.isNotEmpty) '$localApp\\SorDeskAI\\hub\\data\\auth_token.txt',
      if (localApp.isNotEmpty) '$localApp\\RecommendAI\\hub\\data\\auth_token.txt',
      '$exeDir${Platform.pathSeparator}hub${Platform.pathSeparator}data${Platform.pathSeparator}auth_token.txt',
      if (home.isNotEmpty) '$home/.config/recommend/auth_token.txt',
      'data/auth_token.txt',
    ];
    for (final p in candidates) {
      if (p.isEmpty) continue;
      try {
        final f = File(p);
        if (f.existsSync()) {
          final t = f.readAsStringSync().trim();
          if (t.isNotEmpty) {
            _cachedToken = t;
            return t;
          }
        }
      } catch (_) {}
    }
    return null;
  }

  void _sendHostEvt(int connId, Map<String, dynamic> evt) {
    final sender = _hostSenders[connId];
    if (sender == null) return;
    try {
      sender('$evtPrefix${jsonEncode(evt)}');
    } catch (e) {
      debugPrint('[AiBridge] sendHostEvt failed: $e');
    }
  }

  Future<void> _ensureHubWs() async {
    if (_hubWs != null && _hubWs!.readyState == WebSocket.open) return;
    if (_wsConnecting) return;
    _wsConnecting = true;
    try {
      final base = _hubBaseUrl;
      final wsBase = base.startsWith('https://')
          ? base.replaceFirst('https://', 'wss://')
          : base.replaceFirst('http://', 'ws://');
      final tok = _loadAuthToken();
      final uri = tok != null && tok.isNotEmpty
          ? '$wsBase/ws/control?token=${Uri.encodeQueryComponent(tok)}'
          : '$wsBase/ws/control';
      final ws =
          await WebSocket.connect(uri).timeout(const Duration(seconds: 4));
      _hubWs = ws;
      ws.listen(
        (raw) {
          final cid = _activeHostConnId;
          if (cid == null) return;
          try {
            final data = jsonDecode(raw.toString());
            if (data is! Map<String, dynamic>) return;
            final t = (data['type'] ?? '').toString();
            // P0-3: When full-duplex _voiceWs is active, it already forwards dialog/task events via _emit_both.
            // Skip duplicate forwarding on _hubWs to prevent double bubbles / double ask_user cards!
            final voiceActive =
                _voiceWs != null && _voiceWs!.readyState == WebSocket.open;
            if (voiceActive &&
                (t == 'step' ||
                    t == 'task_done' ||
                    t == 'task_stopped' ||
                    t == 'confirm_required' ||
                    t == 'ask_user')) {
              return;
            }
            if (t == 'task_start' ||
                t == 'step' ||
                t == 'task_done' ||
                t == 'task_error' ||
                t == 'task_stopped' ||
                t == 'confirm_required' ||
                t == 'ask_user') {
              _sendHostEvt(cid, _compactEvent(data));
            }
          } catch (_) {}
        },
        onDone: () {
          _hubWs = null;
        },
        onError: (_) {
          _hubWs = null;
        },
        cancelOnError: true,
      );
    } catch (e) {
      debugPrint('[AiBridge] Hub WS connect failed: $e');
      _hubWs = null;
    } finally {
      _wsConnecting = false;
    }
  }

  Future<void> _ensureVoiceWs() async {
    if (_voiceWs != null && _voiceWs!.readyState == WebSocket.open) return;
    if (_voiceWsConnecting) return;
    _voiceWsConnecting = true;
    try {
      final base = _hubBaseUrl;
      final wsBase = base.startsWith('https://')
          ? base.replaceFirst('https://', 'wss://')
          : base.replaceFirst('http://', 'ws://');
      final tok = _loadAuthToken();
      final uri = tok != null && tok.isNotEmpty
          ? '$wsBase/ws/voice_stream?token=${Uri.encodeQueryComponent(tok)}'
          : '$wsBase/ws/voice_stream';
      final ws =
          await WebSocket.connect(uri).timeout(const Duration(seconds: 4));
      _voiceWs = ws;
      ws.listen(
        (raw) {
          final cid = _activeHostConnId;
          if (cid == null) return;
          try {
            final data = jsonDecode(raw.toString());
            if (data is! Map<String, dynamic>) return;
            final t = (data['type'] ?? '').toString();
            if (t == 'tts_chunk' ||
                t == 'tts_stop' ||
                t == 'tts_done' ||
                t == 'barge_in_ack' ||
                t == 'turn_end' ||
                t == 'transcript' ||
                t == 'ask_user' ||
                t == 'step' ||
                t == 'task_done' ||
                t == 'task_stopped' ||
                t == 'confirm_required') {
              _sendHostEvt(cid, _compactEvent(data));
            }
          } catch (_) {}
        },
        onDone: () {
          _voiceWs = null;
        },
        onError: (_) {
          _voiceWs = null;
        },
        cancelOnError: true,
      );
    } catch (e) {
      debugPrint('[AiBridge] Voice WS connect failed: $e');
      _voiceWs = null;
    } finally {
      _voiceWsConnecting = false;
    }
  }

  Map<String, dynamic> _compactEvent(Map<String, dynamic> data) {
    final t = (data['type'] ?? '').toString();
    final eid = data['evt_id'];
    if (t == 'step') {
      return {
        'type': 'step',
        if (eid != null) 'evt_id': eid,
        'action': data['action'] ?? data['tool'] ?? '',
        'thought': data['thought'] ?? '',
        'detail': data['thought'] ?? data['detail'] ?? data['summary'] ?? '',
      };
    }
    if (t == 'task_done') {
      return {
        'type': 'task_done',
        if (eid != null) 'evt_id': eid,
        'ok': data['ok'] ?? true,
        'reply': data['reply'] ?? data['summary'] ?? data['message'] ?? '',
        'brain': data['brain'] ?? data['brain_mode'] ?? 'local',
        'brain_mode': data['brain_mode'] ?? 'local',
      };
    }
    return data;
  }

  void _pruneAssemblers() {
    final now = DateTime.now();
    _assemblers
        .removeWhere((_, a) => now.difference(a.createdAt).inSeconds > 45);
  }

  Future<void> handleIncoming({
    required int id,
    required bool isClientMode,
    required String text,
    required void Function(String msg) sendReply,
  }) async {
    if (isClientMode && text.startsWith(evtPrefix)) {
      try {
        final payload = jsonDecode(text.substring(evtPrefix.length));
        if (payload is Map<String, dynamic>) {
          _handleClientEvent(payload);
        }
      } catch (e) {
        debugPrint('[AiBridge] bad evt json: $e');
      }
      return;
    }

    if (!isClientMode && text.startsWith(reqPrefix)) {
      _hostSenders[id] = sendReply;
      _activeHostConnId = id;
      Map<String, dynamic> req;
      try {
        final decoded = jsonDecode(text.substring(reqPrefix.length));
        if (decoded is! Map<String, dynamic>) return;
        req = decoded;
      } catch (e) {
        debugPrint('[AiBridge] bad req json: $e');
        return;
      }
      await _handleHostRequest(id, req);
    }
  }

  Future<void> _handleHostRequest(int connId, Map<String, dynamic> req) async {
    final op = (req['op'] ?? '').toString();
    if (op == 'ping') {
      bool hubOk = false;
      String asr = 'qwen3-asr-0.6b';
      try {
        final resp = await http
            .get(Uri.parse('$_hubBaseUrl/api/status'), headers: _hubHeaders())
            .timeout(const Duration(seconds: 3));
        if (resp.statusCode == 200) {
          hubOk = true;
          final j = jsonDecode(resp.body);
          if (j is Map && j['asr'] is Map) {
            asr = (j['asr']['model'] ?? j['asr']['engine'] ?? asr).toString();
          }
        }
      } catch (_) {}
      if (hubOk) {
        unawaited(_ensureHubWs());
      }
      _sendHostEvt(connId, {
        'type': 'pong',
        'ok': true,
        'hub_ok': hubOk,
        'asr': asr,
      });
      return;
    }

    if (op == 'voice_chunk') {
      _pruneAssemblers();
      final reqId = (req['id'] ?? '').toString();
      final idx = (req['idx'] is int)
          ? req['idx'] as int
          : int.tryParse('${req['idx']}') ?? 0;
      final total = (req['total'] is int)
          ? req['total'] as int
          : int.tryParse('${req['total']}') ?? 1;
      final data = (req['data'] ?? '').toString();
      if (reqId.isEmpty || total <= 0 || total > 256) return;
      final asm = _assemblers.putIfAbsent(reqId, () => _AudioAssembler(total));
      asm.chunks[idx] = data;
      return;
    }

    if (op == 'voice_end') {
      final reqId = (req['id'] ?? '').toString();
      final brain = (req['brain'] ?? 'local').toString();
      final ext = (req['ext'] ?? '.m4a').toString();
      final asm = _assemblers.remove(reqId);
      if (asm == null || !asm.isComplete) {
        _sendHostEvt(connId, {
          'type': 'task_error',
          'error': '语音分片不完整，请重试',
        });
        return;
      }
      try {
        final bytes = base64Decode(asm.joinBase64());
        await _ensureHubWs();
        final uri = Uri.parse('$_hubBaseUrl/api/voice');
        final mreq = http.MultipartRequest('POST', uri);
        mreq.headers.addAll(_hubHeaders());
        mreq.fields['brain_mode'] = brain;
        mreq.fields['auto_run'] = 'true';
        mreq.files.add(http.MultipartFile.fromBytes(
          'audio',
          bytes,
          filename: 'rustdesk_voice$ext',
        ));
        final streamed = await mreq.send().timeout(const Duration(seconds: 30));
        final body = await streamed.stream.bytesToString();
        if (streamed.statusCode != 200) {
          _sendHostEvt(connId, {
            'type': 'task_error',
            'error': '语音识别失败 (${streamed.statusCode})',
          });
          return;
        }
        final j = jsonDecode(body);
        final tr = (j is Map && j['transcript'] is Map)
            ? Map<String, dynamic>.from(j['transcript'] as Map)
            : <String, dynamic>{};
        final text = (tr['intent'] ?? tr['text'] ?? '').toString().trim();
        _sendHostEvt(connId, {
          'type': 'transcript',
          'text': text,
          'raw': (tr['text'] ?? '').toString(),
          'latency_ms': tr['latency_ms'],
          'engine': tr['engine'] ?? 'qwen3-asr-0.6b',
        });
      } catch (e) {
        _sendHostEvt(connId, {
          'type': 'task_error',
          'error': '宿主语音转发异常: $e',
        });
      }
      return;
    }

    if (op == 'task') {
      final text = (req['text'] ?? '').toString().trim();
      final brain = (req['brain'] ?? 'local').toString();
      if (text.isEmpty) return;
      try {
        await _ensureHubWs();
        final resp = await http
            .post(
              Uri.parse('$_hubBaseUrl/api/task'),
              headers: _hubHeaders(jsonContent: true),
              body: jsonEncode({
                'instruction': text,
                'brain_mode': brain,
                'include_screen': true,
              }),
            )
            .timeout(const Duration(seconds: 10));
        if (resp.statusCode != 200) {
          _sendHostEvt(connId, {
            'type': 'task_error',
            'error': '任务提交失败 (${resp.statusCode})',
          });
        }
      } catch (e) {
        _sendHostEvt(connId, {
          'type': 'task_error',
          'error': '连接宿主 AI 失败: $e',
        });
      }
      return;
    }

    if (op == 'stop') {
      try {
        await http
            .post(Uri.parse('$_hubBaseUrl/api/task/stop'),
                headers: _hubHeaders())
            .timeout(const Duration(seconds: 5));
      } catch (_) {}
      return;
    }

    if (op == 'reset') {
      try {
        await http
            .post(Uri.parse('$_hubBaseUrl/api/chat/reset'),
                headers: _hubHeaders())
            .timeout(const Duration(seconds: 5));
      } catch (_) {}
      return;
    }

    if (op == 'confirm') {
      try {
        await http
            .post(
              Uri.parse('$_hubBaseUrl/api/task/confirm'),
              headers: _hubHeaders(jsonContent: true),
              body: jsonEncode({
                'confirm_id': req['confirm_id'],
                'approved': req['approved'] == true,
              }),
            )
            .timeout(const Duration(seconds: 5));
      } catch (_) {}
      return;
    }

    if (op == 'clarify_reply') {
      try {
        await http
            .post(
              Uri.parse('$_hubBaseUrl/api/task/clarify'),
              headers: _hubHeaders(jsonContent: true),
              body: jsonEncode({
                'clarify_id': req['clarify_id'] ?? '',
                'answer': req['answer'] ?? '',
              }),
            )
            .timeout(const Duration(seconds: 5));
      } catch (_) {}
      return;
    }

    if (op == 'get_settings') {
      final reqId = (req['req_id'] ?? '').toString();
      try {
        final data = await _fetchLocalHostSettingsDirect();
        _sendHostEvt(connId, {'type': 'settings_data', 'req_id': reqId, ...data});
      } catch (e) {
        _sendHostEvt(connId, {
          'type': 'settings_data',
          'req_id': reqId,
          'ok': false,
          'error': '$e',
        });
      }
      return;
    }

    if (op == 'save_settings') {
      final reqId = (req['req_id'] ?? '').toString();
      final patch = req['patch'] is Map
          ? Map<String, dynamic>.from(req['patch'] as Map)
          : <String, dynamic>{};
      try {
        final data = await _saveLocalHostSettingsDirect(patch);
        _sendHostEvt(connId, {'type': 'settings_saved', 'req_id': reqId, ...data});
      } catch (e) {
        _sendHostEvt(connId, {
          'type': 'settings_saved',
          'req_id': reqId,
          'ok': false,
          'error': '$e',
        });
      }
      return;
    }

    if (op == 'test_settings') {
      final reqId = (req['req_id'] ?? '').toString();
      final testPayload = <String, dynamic>{
        'target': (req['target'] ?? 'llm').toString(),
        if (req['base_url'] != null) 'base_url': req['base_url'],
        if (req['api_key'] != null) 'api_key': req['api_key'],
        if (req['model'] != null) 'model': req['model'],
      };
      try {
        final data = await _testLocalHostSettingsDirect(testPayload);
        _sendHostEvt(connId, {
          'type': 'settings_test_result',
          'req_id': reqId,
          ...data,
        });
      } catch (e) {
        _sendHostEvt(connId, {
          'type': 'settings_test_result',
          'req_id': reqId,
          'ok': false,
          'detail': '$e',
        });
      }
      return;
    }

    if (op == 'ops_action') {
      final reqId = (req['req_id'] ?? '').toString();
      final action = (req['action'] ?? 'telemetry').toString();
      try {
        final resp = await http
            .post(
              Uri.parse('$_hubBaseUrl/api/ops/action'),
              headers: _hubHeaders(jsonContent: true),
              body: jsonEncode({'action': action}),
            )
            .timeout(const Duration(seconds: 6));
        if (resp.statusCode == 200) {
          final data = jsonDecode(resp.body) as Map<String, dynamic>;
          _sendHostEvt(connId, {'type': 'ops_result', 'req_id': reqId, ...data});
        } else {
          _sendHostEvt(connId, {
            'type': 'ops_result',
            'req_id': reqId,
            'ok': false,
            'error': '宿主接口返回 ${resp.statusCode}',
          });
        }
      } catch (e) {
        _sendHostEvt(connId, {
          'type': 'ops_result',
          'req_id': reqId,
          'ok': false,
          'error': '$e',
        });
      }
      return;
    }

    if (op == 'stream_start' ||
        op == 'pcm_frame' ||
        op == 'barge_in' ||
        op == 'stream_stop') {
      try {
        await _ensureVoiceWs();
        if (_voiceWs != null && _voiceWs!.readyState == WebSocket.open) {
          _voiceWs!.add(jsonEncode({
            'op': op,
            if (req.containsKey('mode')) 'mode': req['mode'],
            if (req.containsKey('brain')) 'brain_mode': req['brain'],
            if (req.containsKey('data')) 'data': req['data'],
          }));
        }
        if (op == 'stream_stop') {
          try {
            await _voiceWs?.close();
          } catch (_) {}
          _voiceWs = null;
        }
      } catch (e) {
        debugPrint('[AiBridge] voice stream forward err: $e');
      }
      return;
    }
  }
}

class AiFeedItem {
  final String kind; // user | assistant | system | error
  final String text;
  final String tag; // voice | Qwen4 | GPT | 智能混合 | ''
  final DateTime ts;

  AiFeedItem({required this.kind, required this.text, this.tag = ''})
      : ts = DateTime.now();
}

class _AudioAssembler {
  final int total;
  final Map<int, String> chunks = {};
  final DateTime createdAt = DateTime.now();

  _AudioAssembler(this.total);

  bool get isComplete {
    if (chunks.length < total) return false;
    for (int i = 0; i < total; i++) {
      if (!chunks.containsKey(i)) return false;
    }
    return true;
  }

  String joinBase64() {
    final buf = StringBuffer();
    for (int i = 0; i < total; i++) {
      buf.write(chunks[i] ?? '');
    }
    return buf.toString();
  }
}
