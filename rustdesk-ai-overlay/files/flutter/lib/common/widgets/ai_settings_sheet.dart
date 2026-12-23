import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import '../ai_bridge.dart';

/// Unified native AI Model & Engine Settings Sheet shared by BOTH Mobile (via __RDAI__ encrypted
/// tunnel to controlled host) and Desktop (direct local host). Single Source of Truth = Host PC.
class AiSettingsSheet extends StatefulWidget {
  final bool isRemoteClient;

  const AiSettingsSheet({
    Key? key,
    required this.isRemoteClient,
  }) : super(key: key);

  static Future<void> show(
    BuildContext context, {
    required bool isRemoteClient,
    Future<void> Function(bool enable)? onSoftKeyboardToggle,
  }) async {
    if (isRemoteClient && onSoftKeyboardToggle != null) {
      await onSoftKeyboardToggle(true);
    }
    try {
      if (isRemoteClient) {
        await showModalBottomSheet<void>(
          context: context,
          isScrollControlled: true,
          backgroundColor: Colors.transparent,
          builder: (_) => Padding(
            padding: EdgeInsets.only(
              bottom: MediaQuery.of(context).viewInsets.bottom,
            ),
            child: const AiSettingsSheet(isRemoteClient: true),
          ),
        );
      } else {
        await showDialog<void>(
          context: context,
          builder: (_) => const Dialog(
            backgroundColor: Colors.transparent,
            insetPadding: EdgeInsets.all(24),
            child: SizedBox(
              width: 560,
              height: 680,
              child: AiSettingsSheet(isRemoteClient: false),
            ),
          ),
        );
      }
    } finally {
      if (isRemoteClient && onSoftKeyboardToggle != null) {
        await onSoftKeyboardToggle(false);
      }
    }
  }

  @override
  State<AiSettingsSheet> createState() => _AiSettingsSheetState();
}

class _AiSettingsSheetState extends State<AiSettingsSheet> {
  final AiBridge _ai = AiBridge.instance;

  final _llmUrlCtrl = TextEditingController();
  final _llmKeyCtrl = TextEditingController();
  final _llmModelCtrl = TextEditingController();

  final _asrUrlCtrl = TextEditingController();
  final _asrKeyCtrl = TextEditingController();
  final _asrModelCtrl = TextEditingController();

  final _guiUrlCtrl = TextEditingController();
  final _guiKeyCtrl = TextEditingController();
  final _guiModelCtrl = TextEditingController();

  final _wsRootsCtrl = TextEditingController();
  final _openaiUrlCtrl = TextEditingController();
  final _openaiKeyCtrl = TextEditingController();
  final _openaiModelCtrl = TextEditingController();

  bool _loading = true;
  bool _saving = false;
  bool _asrGpuEnabled = true;
  bool _maiUiEnabled = true;
  bool _llmKeyConfigured = false;
  bool _asrKeyConfigured = false;
  bool _guiKeyConfigured = false;
  bool _openaiKeyConfigured = false;

  String _loadError = '';
  String _saveMessage = '';
  bool _saveOk = true;

  String _llmTestMsg = '';
  bool? _llmTestOk;
  String _asrTestMsg = '';
  bool? _asrTestOk;
  String _guiTestMsg = '';
  bool? _guiTestOk;

  // Built-in zero-config base status
  String _ocrEngine = '-';
  String _asrEngine = '-';
  String _guiEngine = '-';
  String _turnEngine = 'Silero VAD + Smart Turn v3.2';
  String _wsSummary = '-';
  bool _llmOnline = false;

  static const List<Map<String, String>> _defaultPresets = [
    {'label': '本机 KllmQ', 'url': 'http://127.0.0.1:8731/v1', 'model': 'kllmq-qwen4-35b-a3b'},
    {'label': 'Ollama', 'url': 'http://127.0.0.1:11434/v1', 'model': 'qwen2.5vl:7b'},
    {'label': 'LM Studio', 'url': 'http://127.0.0.1:1234/v1', 'model': 'qwen2.5-vl-7b-instruct'},
    {'label': '阿里云百炼', 'url': 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'model': 'qwen-vl-max-latest'},
    {'label': 'OpenAI / 中转', 'url': 'https://api.openai.com/v1', 'model': 'gpt-4o'},
  ];

  @override
  void initState() {
    super.initState();
    _loadSettings();
  }

  @override
  void dispose() {
    _llmUrlCtrl.dispose();
    _llmKeyCtrl.dispose();
    _llmModelCtrl.dispose();
    _asrUrlCtrl.dispose();
    _asrKeyCtrl.dispose();
    _asrModelCtrl.dispose();
    _guiUrlCtrl.dispose();
    _guiKeyCtrl.dispose();
    _guiModelCtrl.dispose();
    _wsRootsCtrl.dispose();
    _openaiUrlCtrl.dispose();
    _openaiKeyCtrl.dispose();
    _openaiModelCtrl.dispose();
    super.dispose();
  }

  Future<void> _loadSettings() async {
    setState(() {
      _loading = true;
      _loadError = '';
    });
    try {
      if (!widget.isRemoteClient) {
        await _ai.ensureLocalHubRunning();
      }
      final data = await _ai.fetchHostSettings(
        isRemoteClient: widget.isRemoteClient,
      );
      if (data['ok'] != true) {
        throw StateError((data['error'] ?? '获取主机配置失败').toString());
      }
      _applyData(data);
    } catch (e) {
      if (mounted) {
        setState(() {
          _loadError = e.toString().replaceFirst('Bad state: ', '');
          _loading = false;
        });
      }
    }
  }

  void _applyData(Map<String, dynamic> data) {
    final cfg = data['config'] is Map
        ? Map<String, dynamic>.from(data['config'] as Map)
        : <String, dynamic>{};
    final llm = data['local_llm'] is Map
        ? Map<String, dynamic>.from(data['local_llm'] as Map)
        : <String, dynamic>{};
    final ocr = data['local_ocr'] is Map
        ? Map<String, dynamic>.from(data['local_ocr'] as Map)
        : <String, dynamic>{};
    final asr = data['asr'] is Map
        ? Map<String, dynamic>.from(data['asr'] as Map)
        : <String, dynamic>{};
    final gui = data['gui_grounder'] is Map
        ? Map<String, dynamic>.from(data['gui_grounder'] as Map)
        : <String, dynamic>{};
    final turn = data['turn_detector'] is Map
        ? Map<String, dynamic>.from(data['turn_detector'] as Map)
        : <String, dynamic>{};
    final ws = data['workspace'] is Map
        ? Map<String, dynamic>.from(data['workspace'] as Map)
        : <String, dynamic>{};

    _llmUrlCtrl.text = (cfg['local_llm_base_url'] ?? '').toString();
    _llmModelCtrl.text = (cfg['local_llm_model'] ?? '').toString();
    _llmKeyConfigured = cfg['local_llm_configured'] == true;

    _asrUrlCtrl.text = (cfg['asr_base_url'] ?? '').toString();
    _asrModelCtrl.text = (cfg['asr_model'] ?? '').toString();
    _asrKeyConfigured = cfg['asr_configured'] == true;
    _asrGpuEnabled = cfg['asr_gpu_enabled'] != false;

    _guiUrlCtrl.text = (cfg['gui_base_url'] ?? '').toString();
    _guiModelCtrl.text = (cfg['gui_model'] ?? 'MAI-UI-8B').toString();
    _guiKeyConfigured = cfg['gui_configured'] == true;
    _maiUiEnabled = cfg['mai_ui_enabled'] != false;

    _wsRootsCtrl.text = (cfg['workspace_roots'] ?? '').toString();
    _openaiUrlCtrl.text = (cfg['openai_base_url'] ?? 'https://api.openai.com/v1').toString();
    _openaiModelCtrl.text = (cfg['openai_model'] ?? 'gpt-4o').toString();
    _openaiKeyConfigured = cfg['openai_configured'] == true;

    if (mounted) {
      setState(() {
        _llmOnline = llm['online'] == true;
        _ocrEngine = (ocr['engine'] ?? (ocr['online'] == true ? 'RapidOCR 就绪' : '未就绪')).toString();
        _asrEngine = (asr['engine'] ?? 'SenseVoice-Small (内置)').toString();
        _guiEngine = (gui['engine'] ?? '主大脑兜底').toString();
        _turnEngine = (turn['model'] ?? 'Silero VAD + Smart Turn v3.2').toString();
        _wsSummary = '已索引 ${ws['total_indexed_folders'] ?? 0} 目录 / ${ws['recent_ide_folders'] ?? 0} 最近项目';
        _loading = false;
      });
    }
  }

  Future<void> _runTest(String target) async {
    setState(() {
      if (target == 'llm') {
        _llmTestOk = null;
        _llmTestMsg = '正在测试连通性...';
      } else if (target == 'asr') {
        _asrTestOk = null;
        _asrTestMsg = '正在检测语音引擎...';
      } else if (target == 'gui') {
        _guiTestOk = null;
        _guiTestMsg = '正在检测图标定位...';
      }
    });
    final req = <String, dynamic>{'target': target};
    if (target == 'llm') {
      req['base_url'] = _llmUrlCtrl.text.trim();
      req['model'] = _llmModelCtrl.text.trim();
      if (_llmKeyCtrl.text.trim().isNotEmpty) req['api_key'] = _llmKeyCtrl.text.trim();
    } else if (target == 'asr') {
      req['base_url'] = _asrUrlCtrl.text.trim();
      req['model'] = _asrModelCtrl.text.trim();
      if (_asrKeyCtrl.text.trim().isNotEmpty) req['api_key'] = _asrKeyCtrl.text.trim();
    } else if (target == 'gui') {
      req['base_url'] = _guiUrlCtrl.text.trim();
      req['model'] = _guiModelCtrl.text.trim();
      if (_guiKeyCtrl.text.trim().isNotEmpty) req['api_key'] = _guiKeyCtrl.text.trim();
    }
    try {
      final res = await _ai.testHostSettings(
        req,
        isRemoteClient: widget.isRemoteClient,
      );
      final ok = res['ok'] == true;
      final detail = (res['detail'] ?? (ok ? '连通正常' : '连接失败')).toString();
      if (!mounted) return;
      setState(() {
        if (target == 'llm') {
          _llmTestOk = ok;
          _llmTestMsg = '${ok ? "✓ " : "✕ "}$detail';
        } else if (target == 'asr') {
          _asrTestOk = ok;
          _asrTestMsg = '${ok ? "✓ " : "✕ "}$detail';
        } else if (target == 'gui') {
          _guiTestOk = ok;
          _guiTestMsg = '${ok ? "✓ " : "✕ "}$detail';
        }
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        final msg = '✕ $e';
        if (target == 'llm') {
          _llmTestOk = false;
          _llmTestMsg = msg;
        } else if (target == 'asr') {
          _asrTestOk = false;
          _asrTestMsg = msg;
        } else if (target == 'gui') {
          _guiTestOk = false;
          _guiTestMsg = msg;
        }
      });
    }
  }

  Future<void> _saveSettings() async {
    setState(() {
      _saving = true;
      _saveMessage = '';
    });
    final patch = <String, dynamic>{
      'local_llm_base_url': _llmUrlCtrl.text.trim(),
      'local_llm_model': _llmModelCtrl.text.trim(),
      'asr_base_url': _asrUrlCtrl.text.trim(),
      'asr_model': _asrModelCtrl.text.trim(),
      'asr_gpu_enabled': _asrGpuEnabled,
      'gui_base_url': _guiUrlCtrl.text.trim(),
      'gui_model': _guiModelCtrl.text.trim(),
      'mai_ui_enabled': _maiUiEnabled,
      'workspace_roots': _wsRootsCtrl.text.trim(),
      'openai_base_url': _openaiUrlCtrl.text.trim(),
      'openai_model': _openaiModelCtrl.text.trim(),
    };
    if (_llmKeyCtrl.text.trim().isNotEmpty) {
      patch['local_llm_api_key'] = _llmKeyCtrl.text.trim();
    }
    if (_asrKeyCtrl.text.trim().isNotEmpty) {
      patch['asr_api_key'] = _asrKeyCtrl.text.trim();
    }
    if (_guiKeyCtrl.text.trim().isNotEmpty) {
      patch['gui_api_key'] = _guiKeyCtrl.text.trim();
    }
    if (_openaiKeyCtrl.text.trim().isNotEmpty) {
      patch['openai_api_key'] = _openaiKeyCtrl.text.trim();
    }

    try {
      final res = await _ai.saveHostSettings(
        patch,
        isRemoteClient: widget.isRemoteClient,
      );
      if (res['ok'] != true) {
        throw StateError((res['error'] ?? '保存失败').toString());
      }
      _llmKeyCtrl.clear();
      _asrKeyCtrl.clear();
      _guiKeyCtrl.clear();
      _openaiKeyCtrl.clear();
      _applyData(res);
      if (mounted) {
        setState(() {
          _saving = false;
          _saveOk = true;
          _saveMessage = '已同步至主机并立即生效 ✓';
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          _saving = false;
          _saveOk = false;
          _saveMessage = '保存失败: $e';
        });
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final maxH = widget.isRemoteClient
        ? MediaQuery.of(context).size.height * 0.84
        : 680.0;
    return Container(
      key: const Key('rdai_settings_sheet'),
      constraints: BoxConstraints(maxHeight: maxH),
      decoration: BoxDecoration(
        color: const Color(0xFF0B1220),
        borderRadius: BorderRadius.vertical(
          top: const Radius.circular(22),
          bottom: widget.isRemoteClient ? Radius.zero : const Radius.circular(22),
        ),
        border: Border.all(color: const Color(0x4D94A3B8)),
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          _buildHeader(),
          const Divider(height: 1, color: Color(0x2694A3B8)),
          Expanded(
            child: _loading
                ? const Center(
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        CircularProgressIndicator(strokeWidth: 2.2),
                        SizedBox(height: 10),
                        Text('正在从主机同步 AI 配置...',
                            style: TextStyle(color: Color(0xFF94A3B8), fontSize: 13)),
                      ],
                    ),
                  )
                : _loadError.isNotEmpty
                    ? Center(
                        child: Padding(
                          padding: const EdgeInsets.all(20),
                          child: Column(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              const Icon(Icons.cloud_off_rounded,
                                  color: Color(0xFFF59E0B), size: 36),
                              const SizedBox(height: 10),
                              Text(_loadError,
                                  textAlign: TextAlign.center,
                                  style: const TextStyle(
                                      color: Color(0xFFFDE68A), fontSize: 13)),
                              const SizedBox(height: 14),
                              ElevatedButton.icon(
                                onPressed: _loadSettings,
                                icon: const Icon(Icons.refresh_rounded, size: 17),
                                label: const Text('重试连接'),
                              ),
                            ],
                          ),
                        ),
                      )
                    : SingleChildScrollView(
                        padding: const EdgeInsets.fromLTRB(16, 12, 16, 14),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            _buildBaseCard(),
                            const SizedBox(height: 12),
                            _buildPrimaryLlmCard(),
                            const SizedBox(height: 12),
                            _buildAdvancedAccordion(),
                          ],
                        ),
                      ),
          ),
          const Divider(height: 1, color: Color(0x2694A3B8)),
          _buildFooter(),
        ],
      ),
    );
  }

  Widget _buildHeader() {
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 12, 8, 10),
      child: Row(
        children: [
          Container(
            width: 9,
            height: 9,
            decoration: BoxDecoration(
              shape: BoxShape.circle,
              color: _llmOnline ? const Color(0xFF22C55E) : const Color(0xFFF59E0B),
            ),
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  widget.isRemoteClient ? 'AI 模型配置 · 当前主机' : '本机 AI 控屏配置',
                  style: const TextStyle(
                      color: Colors.white,
                      fontSize: 15,
                      fontWeight: FontWeight.w600),
                ),
                const Text(
                  '配置统一保存于被控电脑，手机与电脑实时一致',
                  style: TextStyle(color: Color(0xFF94A3B8), fontSize: 11),
                ),
              ],
            ),
          ),
          IconButton(
            tooltip: '刷新状态',
            onPressed: _loadSettings,
            icon: const Icon(Icons.refresh_rounded,
                color: Color(0xFF94A3B8), size: 20),
          ),
          IconButton(
            key: const Key('rdai_settings_close'),
            tooltip: '关闭',
            onPressed: () => Navigator.of(context).pop(),
            icon: const Icon(Icons.close_rounded,
                color: Colors.white70, size: 22),
          ),
        ],
      ),
    );
  }

  Widget _buildBaseCard() {
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: const Color(0xFF131D31),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: const Color(0x33475569)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Text(
            '内置零配置底座（安装即用 · 0 外部依赖）',
            style: TextStyle(
                color: Color(0xFF7DD3FC),
                fontSize: 12,
                fontWeight: FontWeight.w600),
          ),
          const SizedBox(height: 8),
          _kvRow('语调判停', _turnEngine),
          _kvRow('屏幕 OCR', _ocrEngine),
          _kvRow('语音识别', _asrEngine),
          _kvRow('图标定位', _guiEngine),
          _kvRow('工作区热词', _wsSummary),
        ],
      ),
    );
  }

  Widget _kvRow(String label, String val) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 2.5),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 72,
            child: Text(label,
                style: const TextStyle(color: Color(0xFF94A3B8), fontSize: 12)),
          ),
          Expanded(
            child: Text(val,
                style: const TextStyle(color: Color(0xFFE2E8F0), fontSize: 12)),
          ),
        ],
      ),
    );
  }

  Widget _buildPrimaryLlmCard() {
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: const Color(0xFF131D31),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: const Color(0x4D38BDF8)),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              const Expanded(
                child: Text(
                  '① 主大脑 VLM（必填 · OpenAI 兼容）',
                  style: TextStyle(
                      color: Colors.white,
                      fontSize: 13,
                      fontWeight: FontWeight.w600),
                ),
              ),
              TextButton(
                key: const Key('rdai_test_llm_btn'),
                style: TextButton.styleFrom(
                  backgroundColor: const Color(0xFF1E293B),
                  padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                  minimumSize: const Size(0, 30),
                ),
                onPressed: () => _runTest('llm'),
                child: const Text('测试连通',
                    style: TextStyle(color: Color(0xFF7DD3FC), fontSize: 12)),
              ),
            ],
          ),
          const SizedBox(height: 8),
          Wrap(
            spacing: 6,
            runSpacing: 6,
            children: _defaultPresets.map((p) {
              return GestureDetector(
                onTap: () {
                  HapticFeedback.selectionClick();
                  setState(() {
                    _llmUrlCtrl.text = p['url']!;
                    _llmModelCtrl.text = p['model']!;
                    _llmTestOk = null;
                    _llmTestMsg = '已填入「${p['label']}」模板，点「测试连通」校验';
                  });
                },
                child: Container(
                  padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 5),
                  decoration: BoxDecoration(
                    color: const Color(0xFF1E293B),
                    borderRadius: BorderRadius.circular(10),
                    border: Border.all(color: const Color(0x5538BDF8)),
                  ),
                  child: Text(p['label']!,
                      style: const TextStyle(color: Color(0xFFBAE6FD), fontSize: 11.5)),
                ),
              );
            }).toList(),
          ),
          const SizedBox(height: 10),
          _field('Base URL', _llmUrlCtrl, hint: 'http://127.0.0.1:11434/v1 或云端 /v1'),
          const SizedBox(height: 8),
          _field(
            'API Key（本地 Ollama 可留空）',
            _llmKeyCtrl,
            obscure: true,
            hint: _llmKeyConfigured ? '已配置（留空保持不变）' : 'sk-...',
          ),
          const SizedBox(height: 8),
          _field('模型名称 (Model ID)', _llmModelCtrl, hint: 'qwen-vl-max-latest / qwen2.5vl:7b'),
          if (_llmTestMsg.isNotEmpty) ...[
            const SizedBox(height: 6),
            Text(
              _llmTestMsg,
              style: TextStyle(
                color: _llmTestOk == null
                    ? const Color(0xFF94A3B8)
                    : (_llmTestOk! ? const Color(0xFF4ADE80) : const Color(0xFFF87171)),
                fontSize: 12,
              ),
            ),
          ],
        ],
      ),
    );
  }

  Widget _buildAdvancedAccordion() {
    return Container(
      decoration: BoxDecoration(
        color: const Color(0xFF131D31),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: const Color(0x33475569)),
      ),
      child: Theme(
        data: Theme.of(context).copyWith(dividerColor: Colors.transparent),
        child: ExpansionTile(
          tilePadding: const EdgeInsets.symmetric(horizontal: 12, vertical: 2),
          childrenPadding: const EdgeInsets.fromLTRB(12, 0, 12, 12),
          iconColor: const Color(0xFF7DD3FC),
          collapsedIconColor: const Color(0xFF94A3B8),
          title: const Text(
            '② 可选增强接口（高精度 ASR / 图标 GUI / 工作区）',
            style: TextStyle(color: Color(0xFFE2E8F0), fontSize: 12.5, fontWeight: FontWeight.w600),
          ),
          subtitle: const Text(
            '留空即自动使用本机 GPU 或内置纯 CPU 兜底',
            style: TextStyle(color: Color(0xFF94A3B8), fontSize: 11),
          ),
          children: [
            _subHead('高精度语音识别 ASR', () => _runTest('asr'), '测试语音'),
            _field('外部 ASR Base URL（可选）', _asrUrlCtrl, hint: '留空自动降级；如 https://api.siliconflow.cn/v1'),
            const SizedBox(height: 6),
            _field('ASR API Key', _asrKeyCtrl, obscure: true, hint: _asrKeyConfigured ? '已配置（留空保持不变）' : '留空或 sk-...'),
            const SizedBox(height: 6),
            _field('ASR 模型名', _asrModelCtrl, hint: 'FunAudioLLM/SenseVoiceSmall / whisper-1'),
            SwitchListTile(
              dense: true,
              contentPadding: EdgeInsets.zero,
              title: const Text('优先使用本机 GPU Qwen3-ASR-1.7B',
                  style: TextStyle(color: Color(0xFFCBD5E1), fontSize: 12)),
              value: _asrGpuEnabled,
              onChanged: (v) => setState(() => _asrGpuEnabled = v),
            ),
            if (_asrTestMsg.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(bottom: 6),
                child: Align(
                  alignment: Alignment.centerLeft,
                  child: Text(
                    _asrTestMsg,
                    style: TextStyle(
                      color: _asrTestOk == null
                          ? const Color(0xFF94A3B8)
                          : (_asrTestOk! ? const Color(0xFF4ADE80) : const Color(0xFFF87171)),
                      fontSize: 11.5,
                    ),
                  ),
                ),
              ),
            const Divider(color: Color(0x2694A3B8)),
            _subHead('无文字图标定位 GUI', () => _runTest('gui'), '测试定位'),
            _field('外部 GUI Base URL（可选）', _guiUrlCtrl, hint: '留空自动用本机 MAI-UI 或主大脑'),
            const SizedBox(height: 6),
            _field('GUI API Key', _guiKeyCtrl, obscure: true, hint: _guiKeyConfigured ? '已配置（留空保持不变）' : '留空或 sk-...'),
            const SizedBox(height: 6),
            _field('GUI 模型名', _guiModelCtrl, hint: 'MAI-UI-8B'),
            SwitchListTile(
              dense: true,
              contentPadding: EdgeInsets.zero,
              title: const Text('允许按需启停本机 MAI-UI-8B',
                  style: TextStyle(color: Color(0xFFCBD5E1), fontSize: 12)),
              value: _maiUiEnabled,
              onChanged: (v) => setState(() => _maiUiEnabled = v),
            ),
            if (_guiTestMsg.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(bottom: 6),
                child: Align(
                  alignment: Alignment.centerLeft,
                  child: Text(
                    _guiTestMsg,
                    style: TextStyle(
                      color: _guiTestOk == null
                          ? const Color(0xFF94A3B8)
                          : (_guiTestOk! ? const Color(0xFF4ADE80) : const Color(0xFFF87171)),
                      fontSize: 11.5,
                    ),
                  ),
                ),
              ),
            const Divider(color: Color(0x2694A3B8)),
            _field('自定义工作区目录（逗号分隔，留空自动发现）', _wsRootsCtrl, hint: '如 ~/WorkSpace,~/Projects'),
            const SizedBox(height: 10),
            const Align(
              alignment: Alignment.centerLeft,
              child: Text('备用云端大脑（供抽屉切 GPT 云端 / 智能混合）',
                  style: TextStyle(color: Color(0xFF94A3B8), fontSize: 11.5, fontWeight: FontWeight.w600)),
            ),
            const SizedBox(height: 6),
            _field('OpenAI / 中转 Base URL', _openaiUrlCtrl, hint: 'https://api.openai.com/v1'),
            const SizedBox(height: 6),
            _field('OpenAI / 中转 Key', _openaiKeyCtrl, obscure: true, hint: _openaiKeyConfigured ? '已配置（留空保持不变）' : 'sk-...'),
            const SizedBox(height: 6),
            _field('OpenAI 模型名', _openaiModelCtrl, hint: 'gpt-4o'),
          ],
        ),
      ),
    );
  }

  Widget _subHead(String title, VoidCallback onTest, String btnText) {
    return Row(
      children: [
        Expanded(
          child: Text(title,
              style: const TextStyle(
                  color: Color(0xFFE2E8F0),
                  fontSize: 12,
                  fontWeight: FontWeight.w600)),
        ),
        TextButton(
          style: TextButton.styleFrom(
            backgroundColor: const Color(0xFF1E293B),
            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
            minimumSize: const Size(0, 26),
          ),
          onPressed: onTest,
          child: Text(btnText,
              style: const TextStyle(color: Color(0xFF7DD3FC), fontSize: 11.5)),
        ),
      ],
    );
  }

  Widget _field(
    String label,
    TextEditingController ctrl, {
    String hint = '',
    bool obscure = false,
  }) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(label, style: const TextStyle(color: Color(0xFF94A3B8), fontSize: 11.5)),
        const SizedBox(height: 4),
        TextField(
          controller: ctrl,
          obscureText: obscure,
          style: const TextStyle(color: Colors.white, fontSize: 13),
          decoration: InputDecoration(
            hintText: hint,
            hintStyle: const TextStyle(color: Color(0xFF64748B), fontSize: 12),
            filled: true,
            fillColor: const Color(0xFF070B14),
            isDense: true,
            contentPadding: const EdgeInsets.symmetric(horizontal: 10, vertical: 10),
            border: OutlineInputBorder(
              borderRadius: BorderRadius.circular(10),
              borderSide: const BorderSide(color: Color(0x3394A3B8)),
            ),
            enabledBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(10),
              borderSide: const BorderSide(color: Color(0x3394A3B8)),
            ),
            focusedBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(10),
              borderSide: const BorderSide(color: Color(0xFF38BDF8)),
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildFooter() {
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 10, 16, 14),
      child: Row(
        children: [
          Expanded(
            child: Text(
              _saveMessage,
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(
                color: _saveOk ? const Color(0xFF4ADE80) : const Color(0xFFF87171),
                fontSize: 12,
              ),
            ),
          ),
          const SizedBox(width: 10),
          ElevatedButton(
            key: const Key('rdai_settings_save'),
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFF2563EB),
              foregroundColor: Colors.white,
              padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 10),
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
            ),
            onPressed: (_loading || _saving || _loadError.isNotEmpty) ? null : _saveSettings,
            child: Text(_saving ? '保存中...' : '保存并生效',
                style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w600)),
          ),
        ],
      ),
    );
  }
}
