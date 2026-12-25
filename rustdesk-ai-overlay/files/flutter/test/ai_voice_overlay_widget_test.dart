import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_hbb/common/ai_bridge.dart';
import 'package:flutter_hbb/mobile/widgets/ai_voice_overlay.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  testWidgets(
      'WeChat-style 0ms Listener PTT, live amplitude HUD, slide-up cancel, and soft-keyboard toggle',
      (WidgetTester tester) async {
    final ai = AiBridge.instance;
    ai.panelOpen.value = false;
    ai.isRecording.value = false;
    ai.recordCancelling.value = false;
    ai.isRunning.value = false;
    ai.isSending.value = false;
    ai.hostReady.value = true;
    ai.toastNotice.value = '';
    ai.feed.clear();

    final audioCalls = <String>[];
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(
      const MethodChannel('com.carriez.flutter_hbb/ai_audio'),
      (MethodCall call) async {
        audioCalls.add(call.method);
        if (call.method == 'startRecord') {
          return {'ok': true};
        }
        if (call.method == 'getAmplitude') {
          return 7200;
        }
        if (call.method == 'stopRecord') {
          return {
            'ok': true,
            'bytes': Uint8List.fromList(List<int>.filled(600, 42)),
            'ext': '.m4a',
          };
        }
        if (call.method == 'cancelRecord' ||
            call.method == 'stopDuplexStream' ||
            call.method == 'stopPlayback') {
          return true;
        }
        if (call.method == 'startDuplexStream') {
          return {'ok': true, 'aec': true, 'ns': true, 'sr': 16000};
        }
        return null;
      },
    );
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(
      const MethodChannel('com.carriez.flutter_hbb/ai_audio_stream'),
      (MethodCall call) async => null,
    );

    bool canvasTapped = false;
    bool terminalOpened = false;
    final sent = <String>[];
    final kbStates = <bool>[];

    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: SizedBox(
            width: 390,
            height: 844,
            child: Stack(
              children: [
                Positioned.fill(
                  child: GestureDetector(
                    key: const Key('remote_canvas'),
                    onTap: () => canvasTapped = true,
                    child: Container(color: Colors.black),
                  ),
                ),
                Positioned.fill(
                  child: AiVoiceOverlay(
                    sessionKey: 'test_session_v5',
                    sendProtocolMessage: (msg) => sent.add(msg),
                    onSoftKeyboardToggle: (enable) async {
                      kbStates.add(enable);
                    },
                    onOpenTerminal: () async {
                      terminalOpened = true;
                    },
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
    await tester.pump(const Duration(milliseconds: 200));

    // 1. Ping sent + orb visible + empty canvas taps pass through
    expect(sent.any((m) => m.contains('"op":"ping"')), isTrue);
    final orbFinder = find.byKey(const Key('rdai_floating_orb'));
    expect(orbFinder, findsOneWidget);
    await tester.tapAt(const Offset(100, 100));
    await tester.pump();
    expect(canvasTapped, isTrue);

    // 2. Tap orb -> drawer opens with WeChat-style '按住 说话' bar & NO TTS speaker toggle
    await tester.tap(orbFinder);
    await tester.pump(const Duration(milliseconds: 250));
    expect(find.byKey(const Key('rdai_control_drawer')), findsOneWidget);
    expect(find.text('主大脑'), findsOneWidget);
    expect(find.text('备用云端'), findsOneWidget);
    expect(find.text('智能混合'), findsOneWidget);
    expect(find.text('按住 说话'), findsOneWidget);
    expect(find.byIcon(Icons.volume_up_rounded), findsNothing);
    expect(find.byIcon(Icons.volume_off_rounded), findsNothing);
    expect(ai.ttsEnabled.value, isFalse);
    expect(ai.duplexMode.value, equals('precision'));

    // 3. Test 0ms raw Listener press-down -> immediate HUD -> release -> voice_end sent!
    final pttCenter = tester.getCenter(find.byKey(const Key('rdai_hold_to_talk')));
    final gesture1 = await tester.startGesture(pttCenter);
    await tester.pump(const Duration(milliseconds: 50));
    expect(find.byKey(const Key('rdai_recording_hud')), findsOneWidget);
    expect(find.text('松开 结束'), findsOneWidget);
    expect(audioCalls.contains('startRecord'), isTrue);

    await gesture1.up();
    await tester.pump(const Duration(milliseconds: 200));
    expect(audioCalls.contains('stopRecord'), isTrue);
    expect(sent.any((m) => m.contains('"op":"voice_end"')), isTrue);
    expect(find.byKey(const Key('rdai_recording_hud')), findsNothing);
    ai.isRunning.value = false;
    await tester.pump();

    // 4. Test slide-up > 60px -> cancel state -> release calls cancelRecord, NOT stopRecord!
    final stopCountBefore = audioCalls.where((c) => c == 'stopRecord').length;
    final gesture2 = await tester.startGesture(pttCenter);
    await tester.pump(const Duration(milliseconds: 50));
    await gesture2.moveBy(const Offset(0, -90));
    await tester.pump(const Duration(milliseconds: 50));
    expect(find.text('松开手指，取消发送'), findsOneWidget);
    await gesture2.up();
    await tester.pump(const Duration(milliseconds: 120));
    expect(audioCalls.contains('cancelRecord'), isTrue);
    expect(audioCalls.where((c) => c == 'stopRecord').length, stopCountBefore);

    // 5. Test keyboard button unlocks Android soft keyboard (onSoftKeyboardToggle(true))
    //    and switching back to voice re-locks it (onSoftKeyboardToggle(false))!
    await tester.tap(find.byKey(const Key('rdai_switch_to_text')));
    await tester.pump(const Duration(milliseconds: 150));
    expect(kbStates.isNotEmpty && kbStates.last == true, isTrue);
    expect(find.byKey(const Key('rdai_text_input')), findsOneWidget);

    await tester.tap(find.byKey(const Key('rdai_switch_to_voice')));
    await tester.pump(const Duration(milliseconds: 100));
    expect(kbStates.last, isFalse);
    expect(find.text('按住 说话'), findsOneWidget);

    // 6. Test compact keyboard mode: when viewInsets.bottom > 0 in text mode, quick chips hide!
    await tester.pumpWidget(
      MaterialApp(
        home: MediaQuery(
          data: const MediaQueryData(
            size: Size(390, 844),
            viewInsets: EdgeInsets.only(bottom: 300),
          ),
          child: Scaffold(
            body: SizedBox(
              width: 390,
              height: 844,
              child: AiVoiceOverlay(
                sessionKey: 'test_session_v5_kb',
                sendProtocolMessage: (msg) => sent.add(msg),
                onSoftKeyboardToggle: (enable) async {
                  kbStates.add(enable);
                },
                onOpenTerminal: () async {
                  terminalOpened = true;
                },
              ),
            ),
          ),
        ),
      ),
    );
    await tester.pump(const Duration(milliseconds: 100));
    await tester.tap(find.byKey(const Key('rdai_switch_to_text')));
    await tester.pump(const Duration(milliseconds: 150));
    expect(find.text('看当前屏幕'), findsNothing);
    expect(find.text('电脑状态'), findsNothing);
    expect(find.byKey(const Key('rdai_text_input')), findsOneWidget);
    final drawerRect = tester.getRect(find.byKey(const Key('rdai_control_drawer')));
    expect(drawerRect.height, lessThanOrEqualTo(140));

    // 7. Test v2.0 ask_user clarify banner + option tap -> sends clarify_reply
    await tester.tap(find.byKey(const Key('rdai_switch_to_voice')));
    await tester.pump(const Duration(milliseconds: 100));
    ai.pendingClarify.value = {
      'clarify_id': 'c123',
      'question': '发给微信里的哪位联系人？',
      'options': ['文件传输助手', '张三'],
    };
    await tester.pump(const Duration(milliseconds: 100));
    expect(find.byKey(const Key('rdai_clarify_banner')), findsOneWidget);
    await tester.tap(find.text('文件传输助手'));
    await tester.pump(const Duration(milliseconds: 100));
    expect(sent.any((m) => m.contains('"op":"clarify_reply"') && m.contains('文件传输助手')), isTrue);
    ai.isRunning.value = false;
    await tester.pump();

    // 8. Test v2.3 Hands-Free Precision Direct Call start -> '免提直连' badge -> barge-in -> hangup!
    await tester.tap(find.byKey(const Key('rdai_duplex_toggle')));
    await tester.pump(const Duration(milliseconds: 150));
    expect(find.byKey(const Key('rdai_duplex_active_bar')), findsOneWidget);
    expect(find.text('免提直连'), findsOneWidget);
    expect(find.text('免提中 · 直接说话'), findsOneWidget);
    expect(sent.any((m) => m.contains('"op":"stream_start"') && m.contains('"mode":"precision"')), isTrue);
    ai.isRunning.value = true;
    await tester.pump();
    await tester.tap(find.byKey(const Key('rdai_barge_in_btn')));
    await tester.pump(const Duration(milliseconds: 80));
    expect(sent.any((m) => m.contains('"op":"barge_in"')), isTrue);
    await tester.tap(find.byKey(const Key('rdai_duplex_hangup')));
    await tester.pump(const Duration(milliseconds: 120));
    expect(sent.any((m) => m.contains('"op":"stream_stop"')), isTrue);
    expect(find.text('按住 说话'), findsOneWidget);

    // 9. Test P0-3 evt_id deduplication: duplicate task_done with same evt_id appends only once!
    final beforeLen = ai.feed.length;
    const dupEvt =
        '__RDAI_EVT__:{"type":"task_done","evt_id":"dedup_test_01","reply":"只应显示一次","brain":"Qwen4"}';
    await ai.handleIncoming(
        id: 1, isClientMode: true, text: dupEvt, sendReply: (_) {});
    await ai.handleIncoming(
        id: 1, isClientMode: true, text: dupEvt, sendReply: (_) {});
    await tester.pump(const Duration(milliseconds: 80));
    expect(ai.feed.length, equals(beforeLen + 1));

    // 10. Test v2.3 native RustDesk full-screen AI Settings route via __RDAI__ encrypted RPC + zero auto-spawn toggles!
    await tester.tap(find.byKey(const Key('rdai_open_settings')));
    await tester.pump(const Duration(milliseconds: 350));
    expect(kbStates.last, isTrue);
    final getReqRaw = sent.lastWhere((m) => m.contains('"op":"get_settings"'));
    final getReqId = RegExp(r'"req_id":"([^"]+)"').firstMatch(getReqRaw)!.group(1)!;
    await ai.handleIncoming(
      id: 1,
      isClientMode: true,
      text:
          '__RDAI_EVT__:{"type":"settings_data","req_id":"$getReqId","ok":true,"config":{"local_llm_base_url":"http://127.0.0.1:11434/v1","local_llm_model":"qwen2.5vl:7b","local_llm_configured":true,"asr_base_url":"","asr_model":"Qwen3-ASR-1.7B","gui_base_url":"","gui_model":"MAI-UI-8B"},"local_llm":{"online":true},"local_ocr":{"online":true,"engine":"PP-OCRv6 Small (内置纯CPU)"},"asr":{"engine":"Qwen3-ASR-1.7B (复用主大脑网关)"},"gui_grounder":{"engine":"MAI-UI-8B (复用主大脑网关)"},"workspace":{"total_indexed_folders":258,"recent_ide_folders":10}}',
      sendReply: (_) {},
    );
    await tester.pump(const Duration(milliseconds: 250));
    expect(find.byKey(const Key('rdai_settings_sheet')), findsOneWidget);
    expect(find.text('AI 模型配置 · 当前主机'), findsOneWidget);
    expect(find.text('主大脑 VLM（必填 · OpenAI 兼容）'), findsOneWidget);
    expect(find.text('外部语音与图标定位 API（可选 · 留空使用内置保底）'), findsOneWidget);
    expect(find.text('复用主大脑网关'), findsNWidgets(2));
    expect(find.textContaining(':8006'), findsNothing);
    expect(find.textContaining(':8007'), findsNothing);
    expect(find.textContaining('KllmQ'), findsNothing);
    expect(find.textContaining('允许按需启停'), findsNothing);
    expect(find.textContaining('优先使用本机 GPU'), findsNothing);

    await tester.tap(find.byKey(const Key('rdai_test_llm_btn')));
    await tester.pump(const Duration(milliseconds: 80));
    final testReqRaw = sent.lastWhere((m) => m.contains('"op":"test_settings"'));
    final testReqId = RegExp(r'"req_id":"([^"]+)"').firstMatch(testReqRaw)!.group(1)!;
    await ai.handleIncoming(
      id: 1,
      isClientMode: true,
      text:
          '__RDAI_EVT__:{"type":"settings_test_result","req_id":"$testReqId","ok":true,"detail":"连通正常 (12ms)"}',
      sendReply: (_) {},
    );
    await tester.pump(const Duration(milliseconds: 80));
    expect(find.textContaining('连通正常 (12ms)'), findsOneWidget);

    await tester.tap(find.byKey(const Key('rdai_settings_close')));
    await tester.pump(const Duration(milliseconds: 350));
    await tester.pump(const Duration(milliseconds: 120));
    expect(kbStates.last, isFalse);

    // 11. Test v2.7 SorDesk AI Quick Ops Pill Bar (instant telemetry, direct terminal, privacy toggle)
    expect(find.text('SorDesk AI'), findsOneWidget);
    expect(find.byKey(const Key('rdai_quick_ops_bar')), findsOneWidget);
    await tester.tap(find.byKey(const Key('rdai_ops_terminal')));
    await tester.pump(const Duration(milliseconds: 80));
    expect(terminalOpened, isTrue);

    await tester.tap(find.byKey(const Key('rdai_ops_telemetry')));
    await tester.pump(const Duration(milliseconds: 80));
    final telReqRaw = sent.lastWhere((m) => m.contains('"op":"ops_action"') && m.contains('"telemetry"'));
    final telReqId = RegExp(r'"req_id":"([^"]+)"').firstMatch(telReqRaw)!.group(1)!;
    await ai.handleIncoming(
      id: 1,
      isClientMode: true,
      text:
          '__RDAI_EVT__:{"type":"ops_result","req_id":"$telReqId","ok":true,"privacy":{"enabled":false},"summary":"SorDesk AI 主机状态\\n• AMD GTT: 0.6 / 96.0 GiB · 46°C"}',
      sendReply: (_) {},
    );
    await tester.pump(const Duration(milliseconds: 120));
    expect(find.textContaining('AMD GTT: 0.6 / 96.0 GiB'), findsOneWidget);

    await tester.tap(find.byKey(const Key('rdai_ops_privacy')));
    await tester.pump(const Duration(milliseconds: 80));
    final privReqRaw = sent.lastWhere((m) => m.contains('"op":"ops_action"') && m.contains('"privacy_toggle"'));
    final privReqId = RegExp(r'"req_id":"([^"]+)"').firstMatch(privReqRaw)!.group(1)!;
    await ai.handleIncoming(
      id: 1,
      isClientMode: true,
      text:
          '__RDAI_EVT__:{"type":"ops_result","req_id":"$privReqId","ok":true,"enabled":true,"message":"已开启隐私息屏"}',
      sendReply: (_) {},
    );
    await tester.pump(const Duration(milliseconds: 120));
    expect(ai.privacyScreenOn.value, isTrue);
    expect(find.text('隐私屏·开'), findsOneWidget);

    // Drain any toast notice timer cleanly
    await tester.pump(const Duration(seconds: 4));
    expect(tester.takeException(), isNull);
  });
}
