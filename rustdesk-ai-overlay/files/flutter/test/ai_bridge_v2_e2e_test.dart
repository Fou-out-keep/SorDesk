import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:flutter_hbb/common/ai_bridge.dart';

void main() {
  test('Live E2E v2.0: __RDAI__ full-duplex stream_start -> pcm_frame -> MiniCPM-o -> tts_chunk -> barge_in -> stream_stop', () async {
    final ai = AiBridge.instance;
    final events = <Map<String, dynamic>>[];
    final turnEndCompleter = Completer<Map<String, dynamic>>();
    final replyCompleter = Completer<Map<String, dynamic>>();
    final ttsChunkCompleter = Completer<Map<String, dynamic>>();
    final ttsStopCompleter = Completer<Map<String, dynamic>>();

    void fakeCmSendChat(String raw) {
      expect(raw.startsWith(AiBridge.evtPrefix), isTrue);
      final evt = jsonDecode(raw.substring(AiBridge.evtPrefix.length))
          as Map<String, dynamic>;
      events.add(evt);
      final t = (evt['type'] ?? '').toString();
      if (t == 'turn_end' && !turnEndCompleter.isCompleted) {
        turnEndCompleter.complete(evt);
      }
      if (t == 'task_done' && !replyCompleter.isCompleted) {
        replyCompleter.complete(evt);
      }
      if (t == 'tts_chunk' && !ttsChunkCompleter.isCompleted) {
        ttsChunkCompleter.complete(evt);
      }
      if ((t == 'tts_stop' || t == 'task_stopped') &&
          ttsChunkCompleter.isCompleted &&
          !ttsStopCompleter.isCompleted) {
        ttsStopCompleter.complete(evt);
      }
    }

    // 1. Synthesize real Chinese 16kHz PCM16 via recommend-hub Kokoro v1.1 (0% GPU)
    final synthResp = await http.post(
      Uri.parse('http://127.0.0.1:8770/api/tts/synthesize'),
      headers: {'Content-Type': 'application/json'},
      body: jsonEncode({'text': '你好，帮我看看当前电脑屏幕上显示了什么？'}),
    );
    expect(synthResp.statusCode, 200);
    final pcmSpeech = synthResp.bodyBytes;
    expect(pcmSpeech.length, greaterThan(8000));

    // 2. Start full-duplex stream over RustDesk __RDAI__ channel (host mode)
    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({
        "op": "stream_start",
        "mode": "duplex",
        "brain": "local",
      })}',
      sendReply: fakeCmSendChat,
    );
    await Future<void>.delayed(const Duration(milliseconds: 120));

    // 3. Stream speech + 1.2s trailing silence in 100ms PCM16 chunks
    final silence = Uint8List(16000 * 2 * 12 ~/ 10);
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

    // 4. Verify Smart Turn v3.2 turn_end + MiniCPM-o reply + Kokoro tts_chunk!
    final turnEnd = await turnEndCompleter.future.timeout(const Duration(seconds: 20));
    final reply = await replyCompleter.future.timeout(const Duration(seconds: 60));
    final firstTts = await ttsChunkCompleter.future.timeout(const Duration(seconds: 15));
    expect((reply['reply'] ?? '').toString().isNotEmpty, isTrue);
    expect((firstTts['data'] ?? '').toString().isNotEmpty, isTrue);

    // 5. Trigger instant barge-in and measure stop latency!
    final sw = Stopwatch()..start();
    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "barge_in"})}',
      sendReply: fakeCmSendChat,
    );
    await ttsStopCompleter.future.timeout(const Duration(seconds: 5));
    sw.stop();
    // ignore: avoid_print
    print('DART HOST E2E v2.0 PASS: turnEnd=$turnEnd reply=${reply["reply"]} bargeInMs=${sw.elapsedMilliseconds}ms');
    expect(sw.elapsedMilliseconds, lessThan(200));

    // 6. Clean stream_stop + unload on-demand MiniCPM-o
    await ai.handleIncoming(
      id: 99,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "stream_stop"})}',
      sendReply: fakeCmSendChat,
    );
    await http.post(Uri.parse('http://127.0.0.1:8770/api/v2/model/minicpm_omni/stop'));
  });
}
