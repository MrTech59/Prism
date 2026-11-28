package com.aiserver.app.voice

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import java.io.ByteArrayOutputStream

/** Records microphone audio as 16kHz mono PCM and encodes to WAV bytes. */
class AudioRecorder(private val sampleRate: Int = 16000) {

    private var record: AudioRecord? = null
    private var recording = false
    private val chunks = ByteArrayOutputStream()
    private var thread: Thread? = null

    val isRecording get() = recording

    @SuppressLint("MissingPermission")
    fun start() {
        if (recording) return
        val minBuf = AudioRecord.getMinBufferSize(
            sampleRate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        val rec = AudioRecord(
            MediaRecorder.AudioSource.MIC, sampleRate,
            AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
            minBuf * 2
        )
        record = rec
        chunks.reset()
        rec.startRecording()
        recording = true
        thread = Thread {
            val buf = ByteArray(minBuf)
            while (recording) {
                val n = rec.read(buf, 0, buf.size)
                if (n > 0) chunks.write(buf, 0, n)
            }
        }.also { it.start() }
    }

    fun stop(): ByteArray {
        recording = false
        thread?.join(500)
        record?.stop()
        record?.release()
        record = null
        return toWav(chunks.toByteArray(), sampleRate)
    }

    companion object {
        internal fun toWav(pcm: ByteArray, rate: Int): ByteArray {
        val out = ByteArrayOutputStream(44 + pcm.size)
        val dataLen = pcm.size
        fun u32(v: Int) = byteArrayOf(
            (v and 0xff).toByte(), ((v shr 8) and 0xff).toByte(),
            ((v shr 16) and 0xff).toByte(), ((v shr 24) and 0xff).toByte()
        )
        fun u16(v: Int) = byteArrayOf((v and 0xff).toByte(), ((v shr 8) and 0xff).toByte())
        fun str(s: String) = s.toByteArray(Charsets.US_ASCII)
        out.write(str("RIFF")); out.write(u32(36 + dataLen)); out.write(str("WAVE"))
        out.write(str("fmt ")); out.write(u32(16)); out.write(u16(1)); out.write(u16(1))
        out.write(u32(rate)); out.write(u32(rate * 2)); out.write(u16(2)); out.write(u16(16))
        out.write(str("data")); out.write(u32(dataLen))
        out.write(pcm)
        return out.toByteArray()
        }
    }
}
