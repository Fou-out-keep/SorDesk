import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_hbb/common/ai_bridge.dart';

void main() {
  test('Live E2E: __RDAI__ ping + chunked voice -> Qwen3-ASR + Qwen4', () async {
    final ai = AiBridge.instance;
    final hostEvents = <Map<String, dynamic>>[];
    final pongCompleter = Completer<Map<String, dynamic>>();
    final transcriptCompleter = Completer<Map<String, dynamic>>();

    void fakeCmSendChat(String raw) {
      expect(raw.startsWith(AiBridge.evtPrefix), isTrue);
      final evt = jsonDecode(raw.substring(AiBridge.evtPrefix.length))
          as Map<String, dynamic>;
      hostEvents.add(evt);
      // Also feed back into client handler to verify client state updates
      ai.handleIncoming(
        id: -1,
        isClientMode: true,
        text: raw,
        sendReply: (_) {},
      );
      if (evt['type'] == 'pong' && !pongCompleter.isCompleted) {
        pongCompleter.complete(evt);
      }
      if (evt['type'] == 'transcript' && !transcriptCompleter.isCompleted) {
        transcriptCompleter.complete(evt);
      }
    }

    // 1. Test ping -> pong over __RDAI__ protocol
    await ai.handleIncoming(
      id: 42,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "ping"})}',
      sendReply: fakeCmSendChat,
    );
    final pong = await pongCompleter.future.timeout(const Duration(seconds: 5));
    expect(pong['ok'], isTrue);
    expect(pong['hub_ok'], isTrue);
    expect(ai.hostReady.value, isTrue);

    // 2. Test chunked voice upload (uses TEST_WAV_PATH env var if provided, else minimal valid 16kHz WAV)
    final envWav = Platform.environment['TEST_WAV_PATH'] ?? '';
    final bytes = (envWav.isNotEmpty && File(envWav).existsSync())
        ? File(envWav).readAsBytesSync()
        : Uint8List.fromList([
            ...utf8.encode('RIFF'),
            0x24, 0x08, 0x00, 0x00,
            ...utf8.encode('WAVEfmt '),
            16, 0, 0, 0, 1, 0, 1, 0,
            0x80, 0x3E, 0, 0, 0x00, 0x7D, 0, 0, 2, 0, 16, 0,
            ...utf8.encode('data'),
            0x00, 0x08, 0x00, 0x00,
            ...List<int>.filled(2048, 0),
          ]);
    final b64 = base64Encode(bytes);
    const chunkSize = 16384;
    final total = (b64.length + chunkSize - 1) ~/ chunkSize;
    final reqId = 'e2e_${DateTime.now().millisecondsSinceEpoch}';

    for (int i = 0; i < total; i++) {
      final start = i * chunkSize;
      final end = (start + chunkSize < b64.length) ? start + chunkSize : b64.length;
      await ai.handleIncoming(
        id: 42,
        isClientMode: false,
        text: '${AiBridge.reqPrefix}${jsonEncode({
          "op": "voice_chunk",
          "id": reqId,
          "idx": i,
          "total": total,
          "data": b64.substring(start, end),
        })}',
        sendReply: fakeCmSendChat,
      );
    }

    // Trigger voice_end and immediately stop task after transcript arrives so we don't click user's desktop
    await ai.handleIncoming(
      id: 42,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({
        "op": "voice_end",
        "id": reqId,
        "total": total,
        "ext": ".wav",
        "brain": "local",
      })}',
      sendReply: fakeCmSendChat,
    );
    final tr =
        await transcriptCompleter.future.timeout(const Duration(seconds: 20));
    await ai.handleIncoming(
      id: 42,
      isClientMode: false,
      text: '${AiBridge.reqPrefix}${jsonEncode({"op": "stop"})}',
      sendReply: fakeCmSendChat,
    );

    // ignore: avoid_print
    print('E2E PONG: $pong');
    // ignore: avoid_print
    print('E2E TRANSCRIPT: $tr');
    expect((tr['text'] ?? '').toString().trim().isNotEmpty, isTrue);
    expect(ai.feed.isNotEmpty, isTrue);
  });
}
