package com.carriez.flutter_hbb

import android.app.Activity
import android.media.MediaRecorder
import android.os.Build
import android.speech.tts.TextToSpeech
import android.util.Log
import com.hjq.permissions.OnPermissionCallback
import com.hjq.permissions.Permission
import com.hjq.permissions.XXPermissions
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import java.io.File
import java.util.Locale

class AiAudioPlugin(private val activity: Activity) : MethodChannel.MethodCallHandler {
    companion object {
        const val CHANNEL = "com.carriez.flutter_hbb/ai_audio"
        private const val TAG = "AiAudioPlugin"
    }

    private var channel: MethodChannel? = null
    private var recorder: MediaRecorder? = null
    private var outputFile: File? = null
    private var recordStartMs: Long = 0L
    private var tts: TextToSpeech? = null
    private var ttsReady: Boolean = false
    private var pendingSpeakText: String? = null

    fun attach(messenger: BinaryMessenger) {
        channel = MethodChannel(messenger, CHANNEL)
        channel?.setMethodCallHandler(this)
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
            "speak" -> {
                val text = (call.argument<String>("text") ?: "").trim()
                speak(text)
                result.success(true)
            }
            "stopSpeak" -> {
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

    private fun startRecord(result: MethodChannel.Result) {
        if (!XXPermissions.isGranted(activity, Permission.RECORD_AUDIO)) {
            XXPermissions.with(activity)
                .permission(Permission.RECORD_AUDIO)
                .request(object : OnPermissionCallback {
                    override fun onGranted(permissions: MutableList<String>, allGranted: Boolean) {
                        // Return need_permission so press-and-hold UI resets cleanly and next press records immediately
                        result.success(mapOf("ok" to false, "need_permission" to true, "granted" to allGranted))
                    }

                    override fun onDenied(permissions: MutableList<String>, doNotAskAgain: Boolean) {
                        result.success(mapOf("ok" to false, "need_permission" to true, "granted" to false))
                    }
                })
            return
        }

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
        cancelRecord()
        try {
            tts?.stop()
            tts?.shutdown()
        } catch (_: Exception) {
        }
        tts = null
        ttsReady = false
        channel?.setMethodCallHandler(null)
        channel = null
    }
}
