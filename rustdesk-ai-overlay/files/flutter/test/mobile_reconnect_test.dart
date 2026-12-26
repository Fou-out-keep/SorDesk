import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_hbb/models/model.dart';

void main() {
  group('FfiModel.isTransientNetworkReconnectError', () {
    test('matches exact Android background timeout screenshot error', () {
      expect(
        FfiModel.isTransientNetworkReconnectError(
          'Connection Error',
          'Failed to connect to 8.163.38.26:21116: deadline has elapsed: 请稍后再试',
        ),
        isTrue,
      );
    });

    test('matches socket reset, offline, and network unreachable errors', () {
      for (final msg in [
        'Connection reset by peer (os error 104)',
        'Remote desktop is offline',
        'Software caused connection abort (os error 103)',
        'Network is unreachable (os error 101)',
        'Broken pipe',
        'Unexpected EOF',
        'Connection timed out',
      ]) {
        expect(
          FfiModel.isTransientNetworkReconnectError('Connection Error', msg),
          isTrue,
          reason: 'Expected transient reconnect match for: $msg',
        );
      }
    });

    test('does not match auth or permission errors', () {
      expect(
        FfiModel.isTransientNetworkReconnectError(
          'Login Error',
          'Wrong Password',
        ),
        isFalse,
      );
      expect(
        FfiModel.isTransientNetworkReconnectError(
          'Connection Error',
          'Incoming only mode',
        ),
        isFalse,
      );
      expect(
        FfiModel.isTransientNetworkReconnectError(
          'Privacy mode',
          'Not supported',
        ),
        isFalse,
      );
    });
  });
}
