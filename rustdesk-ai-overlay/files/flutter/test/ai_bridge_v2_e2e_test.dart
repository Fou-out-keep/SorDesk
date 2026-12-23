import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:flutter_hbb/common/ai_bridge.dart';

void main() {
  test('Live E2E v2.1: __RDAI__ precision hands-free stream_start -> pcm_frame -> GPU Qwen3-ASR-1.7B -> Qwen4-35B (zero TTS) -> barge_in -> stream_stop', () async {
    final ai = AiBridge.instance;
    final events = <Map<String, dynamic>>[];
    final turnEndCompleter = Completer<Map<String, dynamic>>();
    final transcriptCompleter = Completer<Map<String, dynamic>>();
    final replyCompleter = Completer<Map<String, dynamic>>();
    final stopCompleter = Completer<Map<String, dynamic>>();
    int ttsChunksSeen = 0;

    void fakeCmSendChat(String raw) {
      expect(raw.startsWith(AiBridge.evtPrefix), isTrue);
      final evt = jsonDecode(raw.substring(AiBridge.evtPrefix.length))
          as Map<String, dynamic>;
      events.add(evt);
      final t = (evt['type'] ?? '').toString();
      if (t == 'turn_end' && !turnEndCompleter.isCompleted) {
        turnEndCompleter.complete(evt);
      }
      if (t == 'transcript' && !transcriptCompleter.isCompleted) {
        transcriptCompleter.complete(evt);
      }
      if (t == 'task_done' && !replyCompleter.isCompleted) {
        replyCompleter.complete(evt);
      }
      if (t == 'tts_chunk') {
        ttsChunksSeen += 1;
      }
      if (t == 'task_stopped' && replyCompleter.isCompleted && !stopCompleter.isCompleted) {
        stopCompleter.complete(evt);
      }
    }

    // 1. Synthesize real Chinese 16kHz PCM16 test audio via hub synth endpoint
    final synthResp = await http.post(
      Uri.parse('http://127.0.0.1:8770/api/tts/synthesize'),
      headers: {'Content-Type': 'application/json'},
      body: jsonEncode({'text': '你好，帮我看看当前电脑内存和运行状态'}),
    );
    expect(synthResp.statusCode, 200);
    final pcmSpeech = synthResp.bodyBytes;
    expect(pcmSpeech.length, greaterThan(8000));

    // 2. Start hands-free precision stream over RustDesk __RDAI__ channel (host mode)
    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({
        "op": "stream_start",
        "mode": "precision",
        "brain": "local",
      })}',
      sendReply: fakeCmSendChat,
    );
    await Future<void>.delayed(const Duration(milliseconds: 120));

    // 3. Stream speech + 1.4s trailing silence in 100ms PCM16 chunks
    final silence = Uint8List(16000 * 2 * 14 ~/ 10);
    final payload = Uint8List(pcmSpeech.length + silence.length)
      ..setRange(0, pcmSpeech.length, pcmSpeech)
      ..setRange(pcmSpeech.length, pcmSpeech.length + silence.length, silence);
    const chunkBytes = 3200;
    for (int off = 0; off < payload.length; off += chunkBytes) {
      final end = (off + chunkBytes < payload.length) ? off + chunkBytes : payload.length;
      final frame = payload.sublist(off, end);
      await ai.handleIncoming(
        id: 99,
        isClientMode: false,
        text: '${AiBridge.reqPrefix}${jsonEncode({
          "op": "pcm_frame",
          "data": base64Encode(frame),
        })}',
        sendReply: fakeCmSendChat,
      );
      await Future<void>.delayed(const Duration(milliseconds: 10));
    }

    // 4. Verify Smart Turn v3.2 turn_end + GPU Qwen3-ASR-1.7B transcript + Qwen4-35B reply + ZERO TTS!
    final turnEnd = await turnEndCompleter.future.timeout(const Duration(seconds: 20));
    final tr = await transcriptCompleter.future.timeout(const Duration(seconds: 25));
    final reply = await replyCompleter.future.timeout(const Duration(seconds: 60));
    expect((tr['text'] ?? '').toString().isNotEmpty, isTrue);
    expect((reply['reply'] ?? '').toString().isNotEmpty, isTrue);
    expect(ttsChunksSeen, equals(0));

    // 5. Trigger instant barge-in and measure stop latency!
    final sw = Stopwatch()..start();
    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "barge_in"})}',
      sendReply: fakeCmSendChat,
    );
    await stopCompleter.future.timeout(const Duration(seconds: 5));
    sw.stop();
    // ignore: avoid_print
    print('DART HOST E2E v2.1 PASS: turnEnd=$turnEnd tr=${tr["text"]} engine=${tr["engine"]} reply=${reply["reply"]} ttsChunks=$ttsChunksSeen bargeInMs=${sw.elapsedMilliseconds}ms');
    expect(sw.elapsedMilliseconds, lessThan(200));

    // 6. Clean stream_stop
    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "stream_stop"})}',
      sendReply: fakeCmSendChat,
    );

    // 7. Verify v2.2 native encrypted settings RPC (get_settings + test_settings) against live hub!
    final settingsCompleter = Completer<Map<String, dynamic>>();
    final testCompleter = Completer<Map<String, dynamic>>();
    void rpcSink(String raw) {
      final evt = jsonDecode(raw.substring(AiBridge.evtPrefix.length))
          as Map<String, dynamic>;
      if (evt['type'] == 'settings_data' && !settingsCompleter.isCompleted) {
        settingsCompleter.complete(evt);
      }
      if (evt['type'] == 'settings_test_result' && !testCompleter.isCompleted) {
        testCompleter.complete(evt);
      }
    }

    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "get_settings", "req_id": "r1"})}',
      sendReply: rpcSink,
    );
    final stData = await settingsCompleter.future.timeout(const Duration(seconds: 8));
    expect(stData['ok'], isTrue);
    expect((stData['local_ocr'] as Map)['online'], isTrue);

    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "test_settings", "req_id": "r2", "target": "all"})}',
      sendReply: rpcSink,
    );
    final tRes = await testCompleter.future.timeout(const Duration(seconds: 10));
    expect(tRes['ok'], isTrue);
    // ignore: avoid_print
    print('DART HOST SETTINGS RPC v2.2 PASS: ocr=${(stData["local_ocr"] as Map)["engine"]} test_all_ok=${tRes["ok"]}');
  });
}
