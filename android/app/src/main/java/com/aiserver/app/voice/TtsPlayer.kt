package com.aiserver.app.voice

import android.media.MediaPlayer
import com.aiserver.app.data.Api
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Plays TTS WAV clips sequentially from a queue (sentence-level). */
object TtsPlayer {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val queue = ArrayDeque<String>()
    private var playing = false
    private var voice: String? = null

    @Volatile private var activePlayer: MediaPlayer? = null
    @Volatile private var activeLatch: CountDownLatch? = null

    @Synchronized
    fun enqueue(text: String, voice: String?) {
        this.voice = voice
        val clean = text.trim()
        if (clean.isEmpty()) return
        queue.add(clean)
        if (playing) return
        playing = true
        scope.launch { drain() }
    }

    @Synchronized
    fun stop() {
        queue.clear()
    }

    @Synchronized
    fun isBusy(): Boolean = playing || queue.isNotEmpty() || activePlayer != null

    /** Barge-in: drop queued clips and stop whatever is playing right now. */
    @Synchronized
    fun interrupt() {
        queue.clear()
        try { activePlayer?.stop() } catch (_: Exception) {}
        activeLatch?.countDown()
    }

    private suspend fun drain() {
        while (queue.isNotEmpty()) {
            val text = queue.removeFirst()
            try {
                val wav = Api.speak(text, voice)
                playWav(wav)
            } catch (e: Exception) {
                android.util.Log.e("TtsPlayer", "speak failed", e)
            }
        }
        playing = false
    }

    private fun playWav(bytes: ByteArray) {
        val file = File.createTempFile("tts", ".wav")
        file.writeBytes(bytes)
        val mp = MediaPlayer()
        try {
            mp.setDataSource(file.absolutePath)
            mp.prepare()
            mp.start()
            val latch = CountDownLatch(1)
            activePlayer = mp
            activeLatch = latch
            mp.setOnCompletionListener { latch.countDown() }
            mp.setOnErrorListener { _, _, _ -> latch.countDown(); true }
            latch.await(120, TimeUnit.SECONDS)
        } finally {
            if (activePlayer === mp) { activePlayer = null; activeLatch = null }
            mp.release()
            file.delete()
        }
    }
}
