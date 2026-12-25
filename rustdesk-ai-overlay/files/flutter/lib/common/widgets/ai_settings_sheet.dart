import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import '../ai_bridge.dart';

/// SorDesk AI deep-indigo & cyan-blue visual palette matching the brand system,
/// kept local here so widget tests can run without loading native Rust FFI libraries.
const Color _kRdAccent = Color(0xFF0284C7);
const Color _kRdDarkBg = Color(0xFF0F1526);
const Color _kRdDarkCard = Color(0xFF172038);
const Color _kRdLightCard = Color(0xFFF1F5F9);
const Color _kRdLightBorder = Color(0xFFCBD5E1);

/// Unified native AI Model & Engine Settings page/dialog shared by BOTH Mobile (via __RDAI__
/// encrypted tunnel to the controlled host) and Desktop (direct local host).
/// Follows upstream RustDesk's native Light/Dark `Theme.of(context)` styling seamlessly.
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
        // Native full-screen Settings route on Mobile — matches RustDesk's own SettingsPage
        // and gives generous breathing room when the soft keyboard pops up.
        await Navigator.of(context).push<void>(
          MaterialPageRoute(
            fullscreenDialog: true,
            builder: (_) => const AiSettingsSheet(isRemoteClient: true),
          ),
        );
      } else {
        // Native RustDesk Desktop dialog (matches MyTheme.dialogTheme 18px radius & surfaces).
        final theme = Theme.of(context);
        final isDark = theme.brightness == Brightness.dark;
        await showDialog<void>(
          context: context,
          builder: (_) => Dialog(
            backgroundColor: isDark ? _kRdDarkBg : Colors.white,
            elevation: 15,
            insetPadding: const EdgeInsets.all(24),
            shape: RoundedRectangleBorder(
              borderRadius: BorderRadius.circular(18),
              side: BorderSide(
                color: isDark ? _kRdDarkCard : _kRdLightBorder,
                width: 1,
              ),
            ),
            child: const SizedBox(
              width: 580,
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
  bool _llmKeyConfigured = false;
  bool _asrKeyConfigured = false;
  bool _guiKeyConfigured = false;
  bool _openaiKeyConfigured = false;
  bool _advancedExpanded = false;

  String _loadError = '';
  String _saveMessage = '';
  bool _saveOk = true;

  String _llmTestMsg = '';
  bool? _llmTestOk;
  String _asrTestMsg = '';
  bool? _asrTestOk;
  String _guiTestMsg = '';
  bool? _guiTestOk;

  // Read-only runtime summary from host engine
  String _ocrEngine = '-';
  String _asrEngine = '-';
  String _guiEngine = '-';
  String _turnEngine = 'Silero VAD + Smart Turn v3.2';
  String _wsSummary = '-';
  bool _llmOnline = false;

  static const List<Map<String, String>> _llmPresets = [
    {'label': 'Ollama', 'url': 'http://127.0.0.1:11434/v1', 'model': 'qwen2.5vl:7b'},
    {'label': 'LM Studio', 'url': 'http://127.0.0.1:1234/v1', 'model': 'qwen2.5-vl-7b-instruct'},
    {'label': '阿里云百炼', 'url': 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'model': 'qwen-vl-max-latest'},
    {'label': 'OpenAI', 'url': 'https://api.openai.com/v1', 'model': 'gpt-4o'},
    {'label': '自定义网关', 'url': 'http://127.0.0.1:8000/v1', 'model': ''},
  ];

  static const List<Map<String, String>> _asrPresets = [
    {'label': '内置纯CPU (留空)', 'url': '', 'model': '', 'mode': 'builtin'},
    {'label': '复用主大脑网关', 'url': '', 'model': 'Qwen3-ASR-1.7B', 'mode': 'reuse'},
    {'label': '硅基流动', 'url': 'https://api.siliconflow.cn/v1', 'model': 'FunAudioLLM/SenseVoiceSmall'},
    {'label': 'OpenAI Whisper', 'url': 'https://api.openai.com/v1', 'model': 'whisper-1'},
  ];

  static const List<Map<String, String>> _guiPresets = [
    {'label': '主大脑直连 (留空)', 'url': '', 'model': '', 'mode': 'builtin'},
    {'label': '复用主大脑网关', 'url': '', 'model': 'MAI-UI-8B', 'mode': 'reuse'},
    {'label': '独立视觉接口', 'url': 'http://127.0.0.1:8000/v1', 'model': 'MAI-UI-8B'},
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

    _guiUrlCtrl.text = (cfg['gui_base_url'] ?? '').toString();
    _guiModelCtrl.text = (cfg['gui_model'] ?? '').toString();
    _guiKeyConfigured = cfg['gui_configured'] == true;

    _wsRootsCtrl.text = (cfg['workspace_roots'] ?? '').toString();
    _openaiUrlCtrl.text = (cfg['openai_base_url'] ?? 'https://api.openai.com/v1').toString();
    _openaiModelCtrl.text = (cfg['openai_model'] ?? 'gpt-4o').toString();
    _openaiKeyConfigured = cfg['openai_configured'] == true;

    if (mounted) {
      setState(() {
        _llmOnline = llm['online'] == true;
        _ocrEngine = (ocr['engine'] ?? (ocr['online'] == true ? 'RapidOCR 就绪' : '未就绪')).toString();
        _asrEngine = (asr['engine'] ?? 'SenseVoice-Small (内置纯CPU)').toString();
        _guiEngine = (gui['engine'] ?? '未配置外部接口（自动由主大脑看图定位）').toString();
        _turnEngine = (turn['model'] ?? 'Silero VAD + Smart Turn v3.2').toString();
        _wsSummary = '已索引 ${ws['total_indexed_folders'] ?? 0} 目录 · ${ws['recent_ide_folders'] ?? 0} 最近项目';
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
      req['primary_base_url'] = _llmUrlCtrl.text.trim();
      if (_llmKeyCtrl.text.trim().isNotEmpty) req['primary_api_key'] = _llmKeyCtrl.text.trim();
    } else if (target == 'gui') {
      req['base_url'] = _guiUrlCtrl.text.trim();
      req['model'] = _guiModelCtrl.text.trim();
      if (_guiKeyCtrl.text.trim().isNotEmpty) req['api_key'] = _guiKeyCtrl.text.trim();
      req['primary_base_url'] = _llmUrlCtrl.text.trim();
      if (_llmKeyCtrl.text.trim().isNotEmpty) req['primary_api_key'] = _llmKeyCtrl.text.trim();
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
        final msg = '${ok ? "✓ " : "✕ "}$detail';
        if (target == 'llm') {
          _llmTestOk = ok;
          _llmTestMsg = msg;
        } else if (target == 'asr') {
          _asrTestOk = ok;
          _asrTestMsg = msg;
        } else if (target == 'gui') {
          _guiTestOk = ok;
          _guiTestMsg = msg;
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
      'gui_base_url': _guiUrlCtrl.text.trim(),
      'gui_model': _guiModelCtrl.text.trim(),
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
    final theme = Theme.of(context);
    final isDark = theme.brightness == Brightness.dark;
    final bgColor = isDark ? _kRdDarkBg : Colors.white;
    final cardColor = isDark ? _kRdDarkCard : _kRdLightCard;
    final borderColor = isDark ? Colors.white12 : _kRdLightBorder;
    final titleColor = isDark ? Colors.white : Colors.black87;
    final subColor = isDark ? Colors.white60 : Colors.black54;

    final bodyContent = _buildBodyContent(
      isDark: isDark,
      cardColor: cardColor,
      borderColor: borderColor,
      titleColor: titleColor,
      subColor: subColor,
    );

    if (widget.isRemoteClient) {
      // Native RustDesk Mobile full-screen Settings Scaffold
      return Scaffold(
        key: const Key('rdai_settings_sheet'),
        backgroundColor: bgColor,
        appBar: AppBar(
          elevation: 0,
          backgroundColor: isDark ? _kRdDarkCard : _kRdAccent,
          foregroundColor: Colors.white,
          leading: IconButton(
            key: const Key('rdai_settings_close'),
            tooltip: '返回',
            icon: const Icon(Icons.arrow_back_rounded),
            onPressed: () => Navigator.of(context).pop(),
          ),
          title: const Text(
            'AI 模型配置 · 当前主机',
            style: TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
          ),
          actions: [
            IconButton(
              tooltip: '刷新状态',
              icon: const Icon(Icons.refresh_rounded),
              onPressed: _loadSettings,
            ),
          ],
        ),
        body: SafeArea(
          child: Column(
            children: [
              Expanded(child: bodyContent),
              Divider(height: 1, color: borderColor),
              _buildFooter(
                isDark: isDark,
                bgColor: bgColor,
                subColor: subColor,
              ),
            ],
          ),
        ),
      );
    }

    // Native RustDesk Desktop Dialog body
    return ClipRRect(
      borderRadius: BorderRadius.circular(18),
      child: Material(
        key: const Key('rdai_settings_sheet'),
        color: bgColor,
        child: Column(
          children: [
            _buildDesktopHeader(
              isDark: isDark,
              titleColor: titleColor,
              subColor: subColor,
            ),
            Divider(height: 1, color: borderColor),
            Expanded(child: bodyContent),
            Divider(height: 1, color: borderColor),
            _buildFooter(
              isDark: isDark,
              bgColor: bgColor,
              subColor: subColor,
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildDesktopHeader({
    required bool isDark,
    required Color titleColor,
    required Color subColor,
  }) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(20, 14, 12, 12),
      child: Row(
        children: [
          Container(
            width: 9,
            height: 9,
            decoration: BoxDecoration(
              shape: BoxShape.circle,
              color: _llmOnline ? const Color(0xFF16A34A) : const Color(0xFFF59E0B),
            ),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  'SorDesk AI · 本机模型配置',
                  style: TextStyle(
                    color: titleColor,
                    fontSize: 16,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  '配置统一保存于本机，手机远控连接后实时一致',
                  style: TextStyle(color: subColor, fontSize: 12),
                ),
              ],
            ),
          ),
          IconButton(
            tooltip: '刷新状态',
            onPressed: _loadSettings,
            icon: Icon(Icons.refresh_rounded, color: subColor, size: 20),
          ),
          IconButton(
            key: const Key('rdai_settings_close'),
            tooltip: '关闭',
            onPressed: () => Navigator.of(context).pop(),
            icon: Icon(Icons.close_rounded, color: subColor, size: 22),
          ),
        ],
      ),
    );
  }

  Widget _buildBodyContent({
    required bool isDark,
    required Color cardColor,
    required Color borderColor,
    required Color titleColor,
    required Color subColor,
  }) {
    if (_loading) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const CircularProgressIndicator(
              strokeWidth: 2.4,
              valueColor: AlwaysStoppedAnimation<Color>(_kRdAccent),
            ),
            const SizedBox(height: 12),
            Text(
              '正在从主机读取 AI 配置...',
              style: TextStyle(color: subColor, fontSize: 13),
            ),
          ],
        ),
      );
    }

    if (_loadError.isNotEmpty) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.cloud_off_rounded,
                  color: Color(0xFFF59E0B), size: 40),
              const SizedBox(height: 12),
              Text(
                _loadError,
                textAlign: TextAlign.center,
                style: TextStyle(color: titleColor, fontSize: 13.5),
              ),
              const SizedBox(height: 16),
              ElevatedButton.icon(
                style: ElevatedButton.styleFrom(
                  backgroundColor: _kRdAccent,
                  foregroundColor: Colors.white,
                  shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(8)),
                ),
                onPressed: _loadSettings,
                icon: const Icon(Icons.refresh_rounded, size: 18),
                label: const Text('重试连接'),
              ),
            ],
          ),
        ),
      );
    }

    return SingleChildScrollView(
      padding: const EdgeInsets.fromLTRB(16, 14, 16, 20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          _buildSectionHeader(
            '主大脑 VLM（必填 · OpenAI 兼容）',
            trailing: _buildTestButton(
              key: const Key('rdai_test_llm_btn'),
              label: '测试连通',
              isDark: isDark,
              onPressed: () => _runTest('llm'),
            ),
          ),
          _buildCard(
            cardColor: cardColor,
            borderColor: borderColor,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                _buildPresetRow(
                  presets: _llmPresets,
                  currentUrl: _llmUrlCtrl.text.trim(),
                  isDark: isDark,
                  onPick: (p) {
                    setState(() {
                      _llmUrlCtrl.text = p['url']!;
                      _llmModelCtrl.text = p['model']!;
                      _llmTestOk = null;
                      _llmTestMsg = '已填入「${p['label']}」模板，点击「测试连通」校验';
                    });
                  },
                ),
                const SizedBox(height: 12),
                _buildField(
                  label: 'Base URL',
                  ctrl: _llmUrlCtrl,
                  hint: 'http://127.0.0.1:11434/v1 或云端 /v1',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                const SizedBox(height: 10),
                _buildField(
                  label: 'API Key（本地服务可留空）',
                  ctrl: _llmKeyCtrl,
                  obscure: true,
                  hint: _llmKeyConfigured ? '已配置（留空保持不变）' : 'sk-...',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                const SizedBox(height: 10),
                _buildField(
                  label: '模型名称 (Model ID)',
                  ctrl: _llmModelCtrl,
                  hint: 'qwen-vl-max-latest / qwen2.5vl:7b',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                if (_llmTestMsg.isNotEmpty) ...[
                  const SizedBox(height: 8),
                  _buildStatusText(_llmTestMsg, _llmTestOk, isDark, subColor),
                ],
              ],
            ),
          ),

          const SizedBox(height: 16),
          _buildSectionHeader(
            '外部语音与图标定位 API（可选 · 留空使用内置保底）',
          ),
          _buildCard(
            cardColor: cardColor,
            borderColor: borderColor,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                // 1) Optional External High-Precision ASR API
                _buildSubHeader(
                  title: '高精度语音识别 ASR',
                  subtitle: 'URL 与模型名都留空用内置 CPU；只填模型名自动复用主大脑网关与 Key',
                  titleColor: titleColor,
                  subColor: subColor,
                  trailing: _buildTestButton(
                    label: '测试语音',
                    isDark: isDark,
                    onPressed: () => _runTest('asr'),
                  ),
                ),
                const SizedBox(height: 8),
                _buildPresetRow(
                  presets: _asrPresets,
                  currentUrl: _asrUrlCtrl.text.trim(),
                  currentModel: _asrModelCtrl.text.trim(),
                  isDark: isDark,
                  onPick: (p) {
                    setState(() {
                      _asrUrlCtrl.text = p['url']!;
                      if (p['mode'] == 'reuse') {
                        if (_asrModelCtrl.text.trim().isEmpty) {
                          _asrModelCtrl.text = p['model']!;
                        }
                        _asrTestMsg = '已切换为复用主大脑地址与 Key，只需填写语音模型名';
                      } else {
                        _asrModelCtrl.text = p['model']!;
                        _asrTestMsg = p['url']!.isEmpty
                            ? '已切换为内置纯 CPU SenseVoice-Small'
                            : '已填入「${p['label']}」模板';
                      }
                      _asrTestOk = null;
                    });
                  },
                ),
                const SizedBox(height: 10),
                _buildField(
                  label: 'ASR Base URL（可选）',
                  ctrl: _asrUrlCtrl,
                  hint: '留空（无模型名=内置CPU；填模型名=复用主大脑网关）',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                const SizedBox(height: 8),
                _buildField(
                  label: 'ASR API Key',
                  ctrl: _asrKeyCtrl,
                  obscure: true,
                  hint: _asrKeyConfigured ? '已配置（留空保持不变）' : '留空自动复用主大脑 Key，或独立填入 sk-...',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                const SizedBox(height: 8),
                _buildField(
                  label: 'ASR 模型名',
                  ctrl: _asrModelCtrl,
                  hint: '如 Qwen3-ASR-1.7B / whisper-1 / FunAudioLLM/SenseVoiceSmall',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                if (_asrTestMsg.isNotEmpty) ...[
                  const SizedBox(height: 6),
                  _buildStatusText(_asrTestMsg, _asrTestOk, isDark, subColor),
                ],

                Padding(
                  padding: const EdgeInsets.symmetric(vertical: 14),
                  child: Divider(height: 1, color: borderColor),
                ),

                // 2) Optional External GUI Icon Grounding API
                _buildSubHeader(
                  title: '无文字图标定位 GUI',
                  subtitle: '都留空由主大脑直接定位；只填模型名自动复用主大脑网关与 Key',
                  titleColor: titleColor,
                  subColor: subColor,
                  trailing: _buildTestButton(
                    label: '测试定位',
                    isDark: isDark,
                    onPressed: () => _runTest('gui'),
                  ),
                ),
                const SizedBox(height: 8),
                _buildPresetRow(
                  presets: _guiPresets,
                  currentUrl: _guiUrlCtrl.text.trim(),
                  currentModel: _guiModelCtrl.text.trim(),
                  isDark: isDark,
                  onPick: (p) {
                    setState(() {
                      _guiUrlCtrl.text = p['url']!;
                      if (p['mode'] == 'reuse') {
                        if (_guiModelCtrl.text.trim().isEmpty) {
                          _guiModelCtrl.text = p['model']!;
                        }
                        _guiTestMsg = '已切换为复用主大脑地址与 Key，只需填写图标定位模型名';
                      } else {
                        _guiModelCtrl.text = p['model']!;
                        _guiTestMsg = p['url']!.isEmpty
                            ? '已设为留空（由主大脑看图定位）'
                            : '已填入「${p['label']}」模板';
                      }
                      _guiTestOk = null;
                    });
                  },
                ),
                const SizedBox(height: 10),
                _buildField(
                  label: 'GUI Base URL（可选）',
                  ctrl: _guiUrlCtrl,
                  hint: '留空（无模型名=主大脑直连；填模型名=复用主大脑网关）',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                const SizedBox(height: 8),
                _buildField(
                  label: 'GUI API Key',
                  ctrl: _guiKeyCtrl,
                  obscure: true,
                  hint: _guiKeyConfigured ? '已配置（留空保持不变）' : '留空自动复用主大脑 Key，或独立填入 sk-...',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                const SizedBox(height: 8),
                _buildField(
                  label: 'GUI 模型名',
                  ctrl: _guiModelCtrl,
                  hint: '留空关闭专用定位；同网关可填如 MAI-UI-8B / UI-TARS',
                  isDark: isDark,
                  titleColor: titleColor,
                  subColor: subColor,
                  borderColor: borderColor,
                ),
                if (_guiTestMsg.isNotEmpty) ...[
                  const SizedBox(height: 6),
                  _buildStatusText(_guiTestMsg, _guiTestOk, isDark, subColor),
                ],
              ],
            ),
          ),

          const SizedBox(height: 16),
          // Collapsible Advanced Settings (Workspace roots & Secondary Cloud Brain)
          _buildCard(
            cardColor: cardColor,
            borderColor: borderColor,
            padding: EdgeInsets.zero,
            child: Theme(
              data: Theme.of(context).copyWith(dividerColor: Colors.transparent),
              child: ExpansionTile(
                initiallyExpanded: _advancedExpanded,
                onExpansionChanged: (v) => setState(() => _advancedExpanded = v),
                tilePadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 2),
                childrenPadding: const EdgeInsets.fromLTRB(14, 0, 14, 14),
                iconColor: _kRdAccent,
                collapsedIconColor: subColor,
                title: Text(
                  '高级选项（工作区热词 / 备用云端大脑）',
                  style: TextStyle(
                    color: titleColor,
                    fontSize: 13.5,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                subtitle: Text(
                  '按需配置，留空即可正常工作',
                  style: TextStyle(color: subColor, fontSize: 11.5),
                ),
                children: [
                  _buildField(
                    label: '自定义工作区目录（逗号分隔，留空自动发现）',
                    ctrl: _wsRootsCtrl,
                    hint: '如 ~/WorkSpace,~/Projects',
                    isDark: isDark,
                    titleColor: titleColor,
                    subColor: subColor,
                    borderColor: borderColor,
                  ),
                  const SizedBox(height: 12),
                  Align(
                    alignment: Alignment.centerLeft,
                    child: Text(
                      '备用云端大脑（供抽屉切换 GPT 云端 / 智能混合）',
                      style: TextStyle(
                        color: subColor,
                        fontSize: 12,
                        fontWeight: FontWeight.w600,
                      ),
                    ),
                  ),
                  const SizedBox(height: 8),
                  _buildField(
                    label: 'OpenAI / 中转 Base URL',
                    ctrl: _openaiUrlCtrl,
                    hint: 'https://api.openai.com/v1',
                    isDark: isDark,
                    titleColor: titleColor,
                    subColor: subColor,
                    borderColor: borderColor,
                  ),
                  const SizedBox(height: 8),
                  _buildField(
                    label: 'OpenAI / 中转 API Key',
                    ctrl: _openaiKeyCtrl,
                    obscure: true,
                    hint: _openaiKeyConfigured ? '已配置（留空保持不变）' : 'sk-...',
                    isDark: isDark,
                    titleColor: titleColor,
                    subColor: subColor,
                    borderColor: borderColor,
                  ),
                  const SizedBox(height: 8),
                  _buildField(
                    label: 'OpenAI 模型名',
                    ctrl: _openaiModelCtrl,
                    hint: 'gpt-4o',
                    isDark: isDark,
                    titleColor: titleColor,
                    subColor: subColor,
                    borderColor: borderColor,
                  ),
                ],
              ),
            ),
          ),

          const SizedBox(height: 16),
          _buildSectionHeader('当前主机运行状态（纯 CPU 底座 · 零自动拉起）'),
          _buildCard(
            cardColor: cardColor,
            borderColor: borderColor,
            child: Column(
              children: [
                _kvRow('主大脑状态', _llmOnline ? '在线' : '未连通',
                    titleColor: titleColor,
                    subColor: subColor,
                    valueColor: _llmOnline
                        ? (isDark ? const Color(0xFF4ADE80) : const Color(0xFF16A34A))
                        : const Color(0xFFD97706)),
                _kvRow('语调判停', _turnEngine, titleColor: titleColor, subColor: subColor),
                _kvRow('屏幕 OCR', _ocrEngine, titleColor: titleColor, subColor: subColor),
                _kvRow('语音识别', _asrEngine, titleColor: titleColor, subColor: subColor),
                _kvRow('图标定位', _guiEngine, titleColor: titleColor, subColor: subColor),
                _kvRow('工作区索引', _wsSummary, titleColor: titleColor, subColor: subColor),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildSectionHeader(String title, {Widget? trailing}) {
    return Padding(
      padding: const EdgeInsets.only(left: 2, bottom: 8),
      child: Row(
        children: [
          Expanded(
            child: Text(
              title,
              style: const TextStyle(
                color: _kRdAccent,
                fontSize: 13,
                fontWeight: FontWeight.w600,
              ),
            ),
          ),
          if (trailing != null) trailing,
        ],
      ),
    );
  }

  Widget _buildSubHeader({
    required String title,
    required String subtitle,
    required Color titleColor,
    required Color subColor,
    Widget? trailing,
  }) {
    return Row(
      crossAxisAlignment: CrossAxisAlignment.center,
      children: [
        Expanded(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                title,
                style: TextStyle(
                  color: titleColor,
                  fontSize: 13.5,
                  fontWeight: FontWeight.w600,
                ),
              ),
              const SizedBox(height: 2),
              Text(
                subtitle,
                style: TextStyle(color: subColor, fontSize: 11.5),
              ),
            ],
          ),
        ),
        if (trailing != null) trailing,
      ],
    );
  }

  Widget _buildCard({
    required Color cardColor,
    required Color borderColor,
    required Widget child,
    EdgeInsetsGeometry padding = const EdgeInsets.all(14),
  }) {
    return Container(
      width: double.infinity,
      padding: padding,
      decoration: BoxDecoration(
        color: cardColor,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: borderColor, width: 1),
      ),
      child: child,
    );
  }

  Widget _buildTestButton({
    Key? key,
    required String label,
    required bool isDark,
    required VoidCallback onPressed,
  }) {
    return OutlinedButton(
      key: key,
      style: OutlinedButton.styleFrom(
        foregroundColor: _kRdAccent,
        backgroundColor: isDark ? _kRdDarkBg : Colors.white,
        side: BorderSide(color: _kRdAccent.withOpacity(0.55)),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
        minimumSize: const Size(0, 30),
        tapTargetSize: MaterialTapTargetSize.shrinkWrap,
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8)),
      ),
      onPressed: onPressed,
      child: Text(label, style: const TextStyle(fontSize: 12, fontWeight: FontWeight.w500)),
    );
  }

  Widget _buildPresetRow({
    required List<Map<String, String>> presets,
    required String currentUrl,
    String currentModel = '',
    required bool isDark,
    required void Function(Map<String, String>) onPick,
  }) {
    return Wrap(
      spacing: 6,
      runSpacing: 6,
      children: presets.map((p) {
        final pUrl = p['url'] ?? '';
        final pMode = p['mode'] ?? '';
        final bool selected;
        if (pMode == 'reuse') {
          selected = currentUrl.isEmpty && currentModel.isNotEmpty;
        } else if (pMode == 'builtin') {
          selected = currentUrl.isEmpty && currentModel.isEmpty;
        } else {
          selected = pUrl.isNotEmpty && currentUrl == pUrl;
        }
        return InkWell(
          borderRadius: BorderRadius.circular(8),
          onTap: () {
            HapticFeedback.selectionClick();
            onPick(p);
          },
          child: Container(
            padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
            decoration: BoxDecoration(
              color: selected
                  ? _kRdAccent.withOpacity(isDark ? 0.24 : 0.12)
                  : (isDark ? _kRdDarkBg : Colors.white),
              borderRadius: BorderRadius.circular(8),
              border: Border.all(
                color: selected
                    ? _kRdAccent
                    : (isDark ? Colors.white12 : _kRdLightBorder),
              ),
            ),
            child: Text(
              p['label']!,
              style: TextStyle(
                color: selected
                    ? _kRdAccent
                    : (isDark ? Colors.white70 : Colors.black87),
                fontSize: 12,
                fontWeight: selected ? FontWeight.w600 : FontWeight.w400,
              ),
            ),
          ),
        );
      }).toList(),
    );
  }

  Widget _buildField({
    required String label,
    required TextEditingController ctrl,
    required bool isDark,
    required Color titleColor,
    required Color subColor,
    required Color borderColor,
    String hint = '',
    bool obscure = false,
  }) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(label, style: TextStyle(color: subColor, fontSize: 12)),
        const SizedBox(height: 4),
        TextField(
          controller: ctrl,
          obscureText: obscure,
          style: TextStyle(color: titleColor, fontSize: 13.5),
          decoration: InputDecoration(
            hintText: hint,
            hintStyle: TextStyle(
              color: isDark ? Colors.white38 : Colors.black38,
              fontSize: 12.5,
            ),
            filled: true,
            fillColor: isDark ? _kRdDarkBg : Colors.white,
            isDense: true,
            contentPadding:
                const EdgeInsets.symmetric(horizontal: 11, vertical: 10),
            border: OutlineInputBorder(
              borderRadius: BorderRadius.circular(8),
              borderSide: BorderSide(color: borderColor),
            ),
            enabledBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(8),
              borderSide: BorderSide(color: borderColor),
            ),
            focusedBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(8),
              borderSide: const BorderSide(color: _kRdAccent, width: 1.4),
            ),
          ),
        ),
      ],
    );
  }

  Widget _buildStatusText(
      String msg, bool? ok, bool isDark, Color neutralColor) {
    final color = ok == null
        ? neutralColor
        : (ok
            ? (isDark ? const Color(0xFF4ADE80) : const Color(0xFF16A34A))
            : (isDark ? const Color(0xFFF87171) : const Color(0xFFDC2626)));
    return Text(msg, style: TextStyle(color: color, fontSize: 12));
  }

  Widget _kvRow(
    String label,
    String val, {
    required Color titleColor,
    required Color subColor,
    Color? valueColor,
  }) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 3.5),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 78,
            child: Text(label, style: TextStyle(color: subColor, fontSize: 12.5)),
          ),
          Expanded(
            child: Text(
              val,
              style: TextStyle(
                color: valueColor ?? titleColor,
                fontSize: 12.5,
                fontWeight: valueColor != null ? FontWeight.w600 : FontWeight.w400,
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildFooter({
    required bool isDark,
    required Color bgColor,
    required Color subColor,
  }) {
    final okColor = isDark ? const Color(0xFF4ADE80) : const Color(0xFF16A34A);
    final errColor = isDark ? const Color(0xFFF87171) : const Color(0xFFDC2626);
    return Container(
      color: bgColor,
      padding: const EdgeInsets.fromLTRB(16, 10, 16, 12),
      child: Row(
        children: [
          Expanded(
            child: Text(
              _saveMessage.isNotEmpty
                  ? _saveMessage
                  : '保存后实时同步到被控电脑，无需重启',
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(
                color: _saveMessage.isEmpty
                    ? subColor
                    : (_saveOk ? okColor : errColor),
                fontSize: 12,
              ),
            ),
          ),
          const SizedBox(width: 12),
          ElevatedButton(
            key: const Key('rdai_settings_save'),
            style: ElevatedButton.styleFrom(
              backgroundColor: _kRdAccent,
              foregroundColor: Colors.white,
              elevation: 0,
              padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 11),
              shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(8)),
            ),
            onPressed: (_loading || _saving) ? null : _saveSettings,
            child: _saving
                ? const SizedBox(
                    width: 16,
                    height: 16,
                    child: CircularProgressIndicator(
                      strokeWidth: 2,
                      valueColor: AlwaysStoppedAnimation<Color>(Colors.white),
                    ),
                  )
                : const Text(
                    '保存并生效',
                    style: TextStyle(fontSize: 13.5, fontWeight: FontWeight.w600),
                  ),
          ),
        ],
      ),
    );
  }
}
