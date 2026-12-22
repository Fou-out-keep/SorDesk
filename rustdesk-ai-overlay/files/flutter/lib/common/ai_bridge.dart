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
  final RxString toastNotice = ''.obs;
  final RxBool isSending = false.obs;
  final RxBool isRunning = false.obs;
  final RxBool ttsEnabled = true.obs;
  // Default brain MUST remain 'local' (Qwen4 35B on AMD 395)
  final RxString brainMode = 'local'.obs;
  final RxString asrModel = 'qwen3-asr-0.6b'.obs;
  final RxString statusHint = '就绪'.obs;
  final RxString lastReply = ''.obs;
  final RxBool showFloatingReply = false.obs;
  final RxList<AiFeedItem> feed = <AiFeedItem>[].obs;
  final Rxn<Map<String, dynamic>> pendingConfirm = Rxn<Map<String, dynamic>>();

  void Function(String msg)? _clientSender;
  String? _activeSessionKey;
  Timer? _recordTimer;
  Timer? _ampTimer;
  Timer? _toastTimer;
  Timer? _floatingReplyTimer;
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
    statusHint.value = 'Qwen3-ASR 识别中...';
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

  void _handleClientEvent(Map<String, dynamic> evt) {
    final type = (evt['type'] ?? '').toString();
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
    if (type == 'task_done') {
      isRunning.value = false;
      pendingConfirm.value = null;
      final reply = (evt['reply'] ?? evt['summary'] ?? evt['message'] ?? '已完成')
          .toString()
          .trim();
      final brainTag =
          _shortBrainTag((evt['brain'] ?? evt['brain_mode'] ?? brainMode.value).toString());
      lastReply.value = reply;
      _appendFeed(AiFeedItem(kind: 'assistant', text: reply, tag: brainTag));
      statusHint.value = '已就绪';
      if (reply.isNotEmpty) {
        _triggerFloatingReply();
        speak(reply);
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
    if (s.contains('gpt') || s.contains('openai')) return 'GPT';
    if (s.contains('gemini')) return 'Gemini';
    if (s.contains('hybrid')) return '智能混合';
    if (s.contains('极速')) return '极速';
    return 'Qwen4';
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
        return '正在滚动页面...';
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
        return 'GPT';
      case 'hybrid':
        return '智能混合';
      case 'gemini':
        return 'Gemini';
      case 'local':
      default:
        return 'Qwen4';
    }
  }

  // ==================== Host Bridge (Linux Controlled Side) ====================
  final Map<String, _AudioAssembler> _assemblers = {};
  final Map<int, void Function(String)> _hostSenders = {};
  int? _activeHostConnId;
  WebSocket? _hubWs;
  bool _wsConnecting = false;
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
    final candidates = [
      Platform.environment['RUSTDESK_AI_TOKEN_FILE'] ?? '',
      '/home/cheng/WorkSpace/test/ask/recommend/data/auth_token.txt',
      '${Platform.environment['HOME'] ?? ''}/WorkSpace/test/ask/recommend/data/auth_token.txt',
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
            if (t == 'task_start' ||
                t == 'step' ||
                t == 'task_done' ||
                t == 'task_error' ||
                t == 'task_stopped' ||
                t == 'confirm_required') {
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

  Map<String, dynamic> _compactEvent(Map<String, dynamic> data) {
    final t = (data['type'] ?? '').toString();
    if (t == 'step') {
      return {
        'type': 'step',
        'action': data['action'] ?? data['tool'] ?? '',
        'thought': data['thought'] ?? '',
        'detail': data['thought'] ?? data['detail'] ?? data['summary'] ?? '',
      };
    }
    if (t == 'task_done') {
      return {
        'type': 'task_done',
        'ok': data['ok'] ?? true,
        'reply': data['reply'] ?? data['summary'] ?? data['message'] ?? '已完成',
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
