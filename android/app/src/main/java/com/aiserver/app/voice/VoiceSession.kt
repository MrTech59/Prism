package com.aiserver.app.voice

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import java.io.ByteArrayOutputStream

/**
 * Continuous mic capture with energy-based voice activity detection.
 * Emits each finished utterance as WAV bytes via [onUtterance].
 * When TTS is playing, louder/longer speech triggers [onBargeIn] instead.
 */
class VoiceSession(
    private val sampleRate: Int = 16000,
    private val isTtsActive: () -> Boolean,
    private val onUtterance: (ByteArray) -> Unit,
    private val onBargeIn: () -> Unit,
) {
    private var record: AudioRecord? = null
    @Volatile private var running = false
    private var thread: Thread? = null

    private var mode = Mode.IDLE
    private var voiceMs = 0f
    private var silenceMs = 0f
    private var chunks = ByteArrayOutputStream()
    private var chunkSamples = 0

    private enum class Mode { IDLE, MAYBE, UTTERANCE }

    @SuppressLint("MissingPermission")
    fun start() {
        if (running) return
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        val rec = AudioRecord(
            MediaRecorder.AudioSource.VOICE_COMMUNICATION, sampleRate,
            AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
            minBuf * 4
        )
        record = rec
        rec.startRecording()
        running = true
        mode = Mode.IDLE
        thread = Thread {
            val buf = ByteArray(minBuf)
            while (running) {
                val n = rec.read(buf, 0, buf.size)
                if (n > 0) process(buf, n)
            }
        }.also { it.start() }
    }

    fun stop() {
        running = false
        thread?.join(500)
        record?.stop()
        record?.release()
        record = null
    }

    private fun process(buf: ByteArray, n: Int) {
        val samples = n / 2
        var sumSq = 0.0
        for (i in 0 until samples) {
            val s = (buf[i * 2].toInt() and 0xFF) or (buf[i * 2 + 1].toInt() shl 8)
            val v = s.toShort().toFloat() / 32768f
            sumSq += v * v
        }
        val rms = kotlin.math.sqrt(sumSq / samples.coerceAtLeast(1))
        val blockMs = (samples.toFloat() / sampleRate) * 1000f
        val tts = isTtsActive()
        // PCM16-normalized thresholds: speech ~0.02-0.15, silence <0.005
        val startThresh = if (tts) 0.05f else 0.012f
        val sustainMs = if (tts) 450f else 280f

        when (mode) {
            Mode.IDLE -> {
                if (rms > startThresh) {
                    mode = Mode.MAYBE
                    voiceMs = blockMs
                }
            }
            Mode.MAYBE -> {
                if (rms > startThresh * 0.7f) {
                    voiceMs += blockMs
                    if (voiceMs >= sustainMs) beginUtterance(buf, n, tts)
                } else {
                    mode = Mode.IDLE
                }
            }
            Mode.UTTERANCE -> {
                chunks.write(buf, 0, n)
                chunkSamples += samples
                if (rms < 0.006f) silenceMs += blockMs else silenceMs = 0f
                val totalMs = (chunkSamples.toFloat() / sampleRate) * 1000f
                if (silenceMs > 1100f || totalMs > 30000f) endUtterance()
            }
        }
    }

    private fun beginUtterance(buf: ByteArray, n: Int, wasTts: Boolean) {
        mode = Mode.UTTERANCE
        chunks = ByteArrayOutputStream()
        chunkSamples = 0
        silenceMs = 0f
        chunks.write(buf, 0, n)
        chunkSamples += n / 2
        if (wasTts) onBargeIn()
    }

    private fun endUtterance() {
        val pcm = chunks.toByteArray()
        val totalMs = (chunkSamples.toFloat() / sampleRate) * 1000f
        chunks = ByteArrayOutputStream()
        chunkSamples = 0
        mode = Mode.IDLE
        silenceMs = 0f
        if (totalMs < 400f) return
        onUtterance(AudioRecorder.toWav(pcm, sampleRate))
    }
}
