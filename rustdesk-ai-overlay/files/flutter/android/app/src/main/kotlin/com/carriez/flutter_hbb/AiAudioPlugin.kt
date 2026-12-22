package com.carriez.flutter_hbb

import android.app.Activity
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.util.Log
import com.hjq.permissions.OnPermissionCallback
import com.hjq.permissions.Permission
import com.hjq.permissions.XXPermissions
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import java.io.File
import java.util.Locale
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.sqrt

class AiAudioPlugin(private val activity: Activity) : MethodChannel.MethodCallHandler {
    companion object {
        const val CHANNEL = "com.carriez.flutter_hbb/ai_audio"
        const val STREAM_CHANNEL = "com.carriez.flutter_hbb/ai_audio_stream"
        private const val TAG = "AiAudioPlugin"
        private const val STREAM_SR = 16000
        private const val FRAME_BYTES = 6400 // 200ms mono PCM16 @ 16kHz
    }

    private var channel: MethodChannel? = null
    private var streamChannel: EventChannel? = null
    private var streamSink: EventChannel.EventSink? = null
    private val mainHandler = Handler(Looper.getMainLooper())

    // Push-to-talk MediaRecorder
    private var recorder: MediaRecorder? = null
    private var outputFile: File? = null
    private var recordStartMs: Long = 0L

    // Full-duplex streaming AudioRecord + hardware AEC/NS/AGC
    private val duplexRunning = AtomicBoolean(false)
    private var duplexRecord: AudioRecord? = null
    private var duplexThread: Thread? = null
    private var aec: AcousticEchoCanceler? = null
    private var ns: NoiseSuppressor? = null
    private var agc: AutomaticGainControl? = null
    private var sharedAudioSessionId: Int = 0

    // Low-latency streaming PCM16 AudioTrack playback (shares AEC audio session!)
    private var audioTrack: AudioTrack? = null
    private var audioTrackSr: Int = 0
    private var audioTrackSessionId: Int = 0
    private val playExecutor = Executors.newSingleThreadExecutor()
    private val playGen = java.util.concurrent.atomic.AtomicInteger(0)

    // AudioManager communication routing state (restored cleanly on hangup)
    private var commAudioActive: Boolean = false
    private var prevAudioMode: Int = AudioManager.MODE_NORMAL
    private var prevSpeakerOn: Boolean = false

    // System TTS fallback (for non-streamed replies)
    private var tts: TextToSpeech? = null
    private var ttsReady: Boolean = false
    private var pendingSpeakText: String? = null

    fun attach(messenger: BinaryMessenger) {
        channel = MethodChannel(messenger, CHANNEL)
        channel?.setMethodCallHandler(this)

        streamChannel = EventChannel(messenger, STREAM_CHANNEL)
        streamChannel?.setStreamHandler(object : EventChannel.StreamHandler {
            override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                streamSink = events
            }

            override fun onCancel(arguments: Any?) {
                streamSink = null
            }
        })
    }

    override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "hasMicPermission" -> {
                result.success(XXPermissions.isGranted(activity, Permission.RECORD_AUDIO))
            }
            "requestMicPermission" -> {
                requestMicPermission(result)
            }
            "startRecord" -> {
                startRecord(result)
            }
            "stopRecord" -> {
                stopRecord(result)
            }
            "cancelRecord" -> {
                cancelRecord()
                result.success(true)
            }
            "getAmplitude" -> {
                val amp = try {
                    recorder?.maxAmplitude ?: 0
                } catch (_: Exception) {
                    0
                }
                result.success(amp)
            }
            "startDuplexStream" -> {
                startDuplexStream(result)
            }
            "stopDuplexStream" -> {
                stopDuplexStream()
                result.success(true)
            }
            "playPcmChunk" -> {
                val bytes = call.argument<ByteArray>("bytes")
                val sr = call.argument<Int>("sr") ?: STREAM_SR
                if (bytes != null && bytes.isNotEmpty()) {
                    playPcmChunk(bytes, sr)
                }
                result.success(true)
            }
            "stopPlayback" -> {
                stopPlayback()
                result.success(true)
            }
            "speak" -> {
                val text = (call.argument<String>("text") ?: "").trim()
                speak(text)
                result.success(true)
            }
            "stopSpeak" -> {
                stopPlayback()
                try {
                    tts?.stop()
                } catch (_: Exception) {
                }
                result.success(true)
            }
            else -> result.notImplemented()
        }
    }

    private fun requestMicPermission(result: MethodChannel.Result) {
        if (XXPermissions.isGranted(activity, Permission.RECORD_AUDIO)) {
            result.success(true)
            return
        }
        XXPermissions.with(activity)
            .permission(Permission.RECORD_AUDIO)
            .request(object : OnPermissionCallback {
                override fun onGranted(permissions: MutableList<String>, allGranted: Boolean) {
                    result.success(allGranted)
                }

                override fun onDenied(permissions: MutableList<String>, doNotAskAgain: Boolean) {
                    result.success(false)
                }
            })
    }

    // ==================== Full-Duplex Hardware-AEC AudioRecord Stream ====================
    private fun startDuplexStream(result: MethodChannel.Result) {
        if (!XXPermissions.isGranted(activity, Permission.RECORD_AUDIO)) {
            XXPermissions.with(activity)
                .permission(Permission.RECORD_AUDIO)
                .request(object : OnPermissionCallback {
                    override fun onGranted(permissions: MutableList<String>, allGranted: Boolean) {
                        result.success(mapOf("ok" to false, "need_permission" to true, "granted" to allGranted))
                    }

                    override fun onDenied(permissions: MutableList<String>, doNotAskAgain: Boolean) {
                        result.success(mapOf("ok" to false, "need_permission" to true, "granted" to false))
                    }
                })
            return
        }

        stopDuplexStream()
        cancelRecord()
        try {
            // P0-5: Enter MODE_IN_COMMUNICATION + speaker/headset auto-routing BEFORE creating AudioRecord
            // so chip-level Qualcomm/MTK hardware AEC binds cleanly and audio doesn't get stuck in faint earpiece!
            val routedSpeaker = configureCommAudioRouting()

            val minBuf = AudioRecord.getMinBufferSize(
                STREAM_SR,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            val bufSize = maxOf(minBuf * 2, FRAME_BYTES * 2)
            val ar = AudioRecord(
                MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                STREAM_SR,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                bufSize,
            )
            if (ar.state != AudioRecord.STATE_INITIALIZED) {
                ar.release()
                restoreCommAudioRouting()
                result.success(mapOf("ok" to false, "error" to "audio_record_init_failed"))
                return
            }

            val sid = ar.audioSessionId
            sharedAudioSessionId = sid
            // Release any stale AudioTrack from an earlier call so next playback binds to the NEW sessionId!
            playExecutor.execute { releaseAudioTrack() }
            var aecEnabled = false
            var nsEnabled = false
            if (AcousticEchoCanceler.isAvailable()) {
                aec = AcousticEchoCanceler.create(sid)?.apply {
                    enabled = true
                    aecEnabled = enabled
                }
            }
            if (NoiseSuppressor.isAvailable()) {
                ns = NoiseSuppressor.create(sid)?.apply {
                    enabled = true
                    nsEnabled = enabled
                }
            }
            if (AutomaticGainControl.isAvailable()) {
                agc = AutomaticGainControl.create(sid)?.apply { enabled = true }
            }

            duplexRecord = ar
            duplexRunning.set(true)
            ar.startRecording()

            duplexThread = Thread({
                val frame = ByteArray(FRAME_BYTES)
                while (duplexRunning.get()) {
                    var offset = 0
                    while (offset < FRAME_BYTES && duplexRunning.get()) {
                        val n = try {
                            ar.read(frame, offset, FRAME_BYTES - offset)
                        } catch (_: Exception) {
                            -1
                        }
                        if (n <= 0) break
                        offset += n
                    }
                    if (!duplexRunning.get() || offset <= 0) break

                    // Compute normalized RMS level for live waveform animation
                    var sumSq = 0.0
                    val samples = offset / 2
                    for (i in 0 until samples) {
                        val lo = frame[i * 2].toInt() and 0xFF
                        val hi = frame[i * 2 + 1].toInt()
                        val s = (hi shl 8) or lo
                        sumSq += (s * s).toDouble()
                    }
                    val rms = if (samples > 0) sqrt(sumSq / samples) else 0.0
                    val level = (rms / 6000.0).coerceIn(0.04, 1.0)
                    val copy = frame.copyOf(offset)

                    mainHandler.post {
                        try {
                            streamSink?.success(mapOf("pcm" to copy, "level" to level))
                        } catch (_: Exception) {
                        }
                    }
                }
            }, "RdAiDuplexMic").apply { start() }

            Log.i(TAG, "startDuplexStream ok: sr=$STREAM_SR sessionId=$sid aec=$aecEnabled ns=$nsEnabled speaker=$routedSpeaker")
            result.success(
                mapOf(
                    "ok" to true,
                    "aec" to aecEnabled,
                    "ns" to nsEnabled,
                    "speaker" to routedSpeaker,
                    "sessionId" to sid,
                    "sr" to STREAM_SR,
                )
            )
        } catch (e: Exception) {
            Log.e(TAG, "startDuplexStream failed", e)
            stopDuplexStream()
            result.success(mapOf("ok" to false, "error" to (e.message ?: "duplex_failed")))
        }
    }

    @Suppress("DEPRECATION")
    private fun configureCommAudioRouting(): Boolean {
        val am = activity.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return false
        return try {
            if (!commAudioActive) {
                prevAudioMode = am.mode
                prevSpeakerOn = am.isSpeakerphoneOn
                commAudioActive = true
            }
            am.mode = AudioManager.MODE_IN_COMMUNICATION

            val outputs = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
            val hasExternalHeadset = outputs.any { dev ->
                when (dev.type) {
                    AudioDeviceInfo.TYPE_WIRED_HEADSET,
                    AudioDeviceInfo.TYPE_WIRED_HEADPHONES,
                    AudioDeviceInfo.TYPE_USB_HEADSET,
                    AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
                    AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
                    AudioDeviceInfo.TYPE_BLE_HEADSET -> true
                    else -> false
                }
            }

            if (hasExternalHeadset) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    val commDevs = am.availableCommunicationDevices
                    val ext = commDevs.firstOrNull {
                        it.type == AudioDeviceInfo.TYPE_BLE_HEADSET ||
                            it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
                            it.type == AudioDeviceInfo.TYPE_WIRED_HEADSET ||
                            it.type == AudioDeviceInfo.TYPE_USB_HEADSET
                    }
                    if (ext != null) am.setCommunicationDevice(ext)
                } else {
                    am.isSpeakerphoneOn = false
                }
                false
            } else {
                // Default to loud loudspeaker when no headset/Bluetooth is connected (avoid faint earpiece!)
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    val speaker = am.availableCommunicationDevices.firstOrNull {
                        it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER
                    }
                    if (speaker != null) {
                        am.setCommunicationDevice(speaker)
                    } else {
                        am.isSpeakerphoneOn = true
                    }
                } else {
                    am.isSpeakerphoneOn = true
                }
                true
            }
        } catch (e: Exception) {
            Log.w(TAG, "configureCommAudioRouting warning: ${e.message}")
            false
        }
    }

    @Suppress("DEPRECATION")
    private fun restoreCommAudioRouting() {
        if (!commAudioActive) return
        commAudioActive = false
        val am = activity.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                am.clearCommunicationDevice()
            } else {
                am.isSpeakerphoneOn = prevSpeakerOn
            }
            am.mode = prevAudioMode
        } catch (e: Exception) {
            Log.w(TAG, "restoreCommAudioRouting warning: ${e.message}")
        }
    }

    private fun stopDuplexStream() {
        duplexRunning.set(false)
        try {
            duplexRecord?.stop()
        } catch (_: Exception) {
        }
        try {
            duplexThread?.join(400)
        } catch (_: Exception) {
        }
        duplexThread = null
        try {
            aec?.release()
        } catch (_: Exception) {
        }
        try {
            ns?.release()
        } catch (_: Exception) {
        }
        try {
            agc?.release()
        } catch (_: Exception) {
        }
        aec = null
        ns = null
        agc = null
        try {
            duplexRecord?.release()
        } catch (_: Exception) {
        }
        duplexRecord = null
        sharedAudioSessionId = 0
        // P0-5: Release session-bound AudioTrack on hangup so next call NEVER reuses stale AEC sessionId!
        playGen.incrementAndGet()
        playExecutor.execute { releaseAudioTrack() }
        restoreCommAudioRouting()
    }

    // ==================== Low-Latency Streaming AudioTrack (AEC-aligned) ====================
    private fun ensureAudioTrack(sampleRate: Int): AudioTrack? {
        val existing = audioTrack
        val targetSid = sharedAudioSessionId
        if (existing != null &&
            audioTrackSr == sampleRate &&
            audioTrackSessionId == targetSid &&
            existing.state == AudioTrack.STATE_INITIALIZED
        ) {
            return existing
        }
        releaseAudioTrack()
        return try {
            val minBuf = AudioTrack.getMinBufferSize(
                sampleRate,
                AudioFormat.CHANNEL_OUT_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
            )
            val attrs = AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
            val fmt = AudioFormat.Builder()
                .setSampleRate(sampleRate)
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                .build()
            val track = AudioTrack.Builder()
                .setAudioAttributes(attrs)
                .setAudioFormat(fmt)
                .setBufferSizeInBytes(maxOf(minBuf * 2, FRAME_BYTES * 2))
                .setTransferMode(AudioTrack.MODE_STREAM)
                .apply {
                    if (targetSid > 0) {
                        setSessionId(targetSid)
                    }
                }
                .build()
            audioTrack = track
            audioTrackSr = sampleRate
            audioTrackSessionId = targetSid
            Log.i(TAG, "AudioTrack created: sr=$sampleRate sessionId=$targetSid")
            track
        } catch (e: Exception) {
            Log.e(TAG, "ensureAudioTrack failed", e)
            null
        }
    }

    private fun playPcmChunk(bytes: ByteArray, sampleRate: Int) {
        val gen = playGen.get()
        playExecutor.execute {
            if (playGen.get() != gen) return@execute
            val track = ensureAudioTrack(sampleRate) ?: return@execute
            try {
                if (track.playState != AudioTrack.PLAYSTATE_PLAYING) {
                    track.play()
                }
                track.write(bytes, 0, bytes.size, AudioTrack.WRITE_BLOCKING)
            } catch (e: Exception) {
                Log.w(TAG, "playPcmChunk warning: ${e.message}")
            }
        }
    }

    private fun stopPlayback() {
        playGen.incrementAndGet()
        try {
            audioTrack?.let { t ->
                if (t.playState == AudioTrack.PLAYSTATE_PLAYING) {
                    t.pause()
                }
                t.flush()
            }
        } catch (_: Exception) {
        }
    }

    private fun releaseAudioTrack() {
        try {
            audioTrack?.stop()
        } catch (_: Exception) {
        }
        try {
            audioTrack?.release()
        } catch (_: Exception) {
        }
        audioTrack = null
        audioTrackSr = 0
        audioTrackSessionId = 0
    }

    // ==================== WeChat-Style Push-to-Talk MediaRecorder ====================
    private fun startRecord(result: MethodChannel.Result) {
        if (!XXPermissions.isGranted(activity, Permission.RECORD_AUDIO)) {
            XXPermissions.with(activity)
                .permission(Permission.RECORD_AUDIO)
                .request(object : OnPermissionCallback {
                    override fun onGranted(permissions: MutableList<String>, allGranted: Boolean) {
                        result.success(mapOf("ok" to false, "need_permission" to true, "granted" to allGranted))
                    }

                    override fun onDenied(permissions: MutableList<String>, doNotAskAgain: Boolean) {
                        result.success(mapOf("ok" to false, "need_permission" to true, "granted" to false))
                    }
                })
            return
        }

        stopDuplexStream()
        cancelRecord()
        try {
            val file = File(activity.cacheDir, "ai_voice_cmd_${System.currentTimeMillis()}.m4a")
            val mr = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                MediaRecorder(activity)
            } else {
                @Suppress("DEPRECATION")
                MediaRecorder()
            }
            mr.setAudioSource(MediaRecorder.AudioSource.MIC)
            mr.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
            mr.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
            mr.setAudioSamplingRate(16000)
            mr.setAudioChannels(1)
            mr.setAudioEncodingBitRate(24000)
            mr.setOutputFile(file.absolutePath)
            mr.prepare()
            mr.start()

            recorder = mr
            outputFile = file
            recordStartMs = System.currentTimeMillis()
            Log.i(TAG, "startRecord ok -> ${file.name}")
            result.success(mapOf("ok" to true))
        } catch (e: Exception) {
            Log.e(TAG, "startRecord failed", e)
            cancelRecord()
            result.success(mapOf("ok" to false, "error" to (e.message ?: "start_failed")))
        }
    }

    private fun stopRecord(result: MethodChannel.Result) {
        val mr = recorder
        val file = outputFile
        val durationMs = System.currentTimeMillis() - recordStartMs
        recorder = null
        outputFile = null

        if (mr == null || file == null) {
            result.success(mapOf("ok" to false, "error" to "not_recording"))
            return
        }

        try {
            mr.stop()
        } catch (e: Exception) {
            Log.w(TAG, "stopRecord stop() warning: ${e.message}")
        } finally {
            try {
                mr.release()
            } catch (_: Exception) {
            }
        }

        try {
            if (!file.exists() || durationMs < 250 || file.length() < 300) {
                file.delete()
                result.success(mapOf("ok" to false, "error" to "too_short", "duration_ms" to durationMs))
                return
            }
            val bytes = file.readBytes()
            file.delete()
            Log.i(TAG, "stopRecord ok: ${bytes.size} bytes, ${durationMs}ms")
            result.success(
                mapOf(
                    "ok" to true,
                    "bytes" to bytes,
                    "ext" to ".m4a",
                    "duration_ms" to durationMs,
                )
            )
        } catch (e: Exception) {
            Log.e(TAG, "stopRecord read failed", e)
            try {
                file.delete()
            } catch (_: Exception) {
            }
            result.success(mapOf("ok" to false, "error" to (e.message ?: "read_failed")))
        }
    }

    private fun cancelRecord() {
        val mr = recorder
        val file = outputFile
        recorder = null
        outputFile = null
        if (mr != null) {
            try {
                mr.stop()
            } catch (_: Exception) {
            }
            try {
                mr.release()
            } catch (_: Exception) {
            }
        }
        try {
            file?.delete()
        } catch (_: Exception) {
        }
    }

    private fun ensureTts() {
        if (tts != null) return
        tts = TextToSpeech(activity.applicationContext) { status ->
            if (status == TextToSpeech.SUCCESS) {
                val res = tts?.setLanguage(Locale.SIMPLIFIED_CHINESE)
                if (res == TextToSpeech.LANG_MISSING_DATA || res == TextToSpeech.LANG_NOT_SUPPORTED) {
                    tts?.setLanguage(Locale.getDefault())
                }
                tts?.setSpeechRate(1.08f)
                ttsReady = true
                pendingSpeakText?.let { text ->
                    pendingSpeakText = null
                    tts?.speak(text, TextToSpeech.QUEUE_FLUSH, null, "rdai_${System.currentTimeMillis()}")
                }
            }
        }
    }

    private fun speak(text: String) {
        if (text.isEmpty()) return
        val clipped = if (text.length > 260) text.substring(0, 260) else text
        ensureTts()
        if (ttsReady) {
            try {
                tts?.speak(clipped, TextToSpeech.QUEUE_FLUSH, null, "rdai_${System.currentTimeMillis()}")
            } catch (e: Exception) {
                Log.w(TAG, "tts speak failed: ${e.message}")
            }
        } else {
            pendingSpeakText = clipped
        }
    }

    fun dispose() {
        stopDuplexStream()
        stopPlayback()
        releaseAudioTrack()
        cancelRecord()
        try {
            tts?.stop()
            tts?.shutdown()
        } catch (_: Exception) {
        }
        tts = null
        ttsReady = false
        streamSink = null
        streamChannel?.setStreamHandler(null)
        streamChannel = null
        channel?.setMethodCallHandler(null)
        channel = null
    }
}
