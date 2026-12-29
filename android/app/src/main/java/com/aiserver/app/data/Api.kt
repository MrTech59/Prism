package com.aiserver.app.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import com.aiserver.app.data.PairIn
import com.aiserver.app.data.RegenRequest
import java.io.IOException
import java.util.concurrent.TimeUnit

object Api {
    private val json = Json { ignoreUnknownKeys = true }
    private val client = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(300, TimeUnit.SECONDS)
        .build()

    @Volatile var baseUrl: String = ""
    @Volatile var token: String = ""

    @Volatile private var activeCall: okhttp3.Call? = null

    fun cancelStream() {
        activeCall?.cancel()
    }

    private fun url(path: String) = baseUrl.trimEnd('/') + path

    private fun authed(path: String): Request.Builder =
        Request.Builder().url(url(path)).header("Authorization", "Bearer $token")

    private suspend fun execute(req: Request): String = withContext(Dispatchers.IO) {
        client.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}: $body")
            body
        }
    }

    private inline fun <reified T> decode(s: String): T = json.decodeFromString(s)

    suspend fun health(): Result<Boolean> = withContext(Dispatchers.IO) {
        try {
            val resp = client.newCall(Request.Builder().url(url("/health")).build()).execute()
            resp.use { Result.success(it.isSuccessful) }
        } catch (e: Exception) {
            android.util.Log.e("AIClient", "health check failed", e)
            Result.failure(e)
        }
    }

    suspend fun login(username: String, password: String): AuthResponse =
        decode(execute(
            Request.Builder().url(url("/auth/login"))
                .post(json.encodeToString(CredentialsIn(username, password)).toRequestBody(JSON))
                .build()))

    suspend fun register(username: String, password: String): AuthResponse =
        decode(execute(
            Request.Builder().url(url("/auth/register"))
                .post(json.encodeToString(CredentialsIn(username, password)).toRequestBody(JSON))
                .build()))

    suspend fun pair(code: String): AuthResponse =
        decode(execute(
            Request.Builder().url(url("/auth/pair"))
                .post(json.encodeToString(PairIn(code)).toRequestBody(JSON))
                .build()))

    suspend fun listLoginRequests(): LoginRequestsResponse =
        decode(execute(authed("/auth/login-requests/pending").get().build()))

    suspend fun approveLoginRequest(id: String) {
        execute(authed("/auth/login-requests/$id/approve").post("{}".toRequestBody(JSON)).build())
    }

    suspend fun denyLoginRequest(id: String) {
        execute(authed("/auth/login-requests/$id/deny").post("{}".toRequestBody(JSON)).build())
    }

    suspend fun me(): AuthUser =
        decode<MeResponse>(execute(authed("/auth/me").get().build())).user

    suspend fun logout() {
        try {
            execute(authed("/auth/logout").post("{}".toRequestBody(JSON)).build())
        } catch (_: Exception) { /* best effort */ }
    }

    suspend fun listModels(): ModelsResponse =
        decode(execute(authed("/chat/models").get().build()))

    suspend fun getSettings(): ServerSettings =
        decode(execute(authed("/settings").get().build()))

    suspend fun saveSettings(body: ServerSettingsIn) {
        execute(authed("/settings").put(json.encodeToString(body).toRequestBody(JSON)).build())
    }

    suspend fun listAvailableModels(): AvailableModels =
        decode(execute(authed("/settings/models/available").get().build()))

    suspend fun listVoices(): VoicesResponse =
        decode(execute(authed("/voice/voices").get().build()))

    suspend fun listConversations(): List<Conversation> =
        decode(execute(authed("/conversations").get().build()))

    suspend fun createConversation(): Conversation =
        decode(execute(authed("/conversations").post("{}".toRequestBody(JSON)).build()))

    suspend fun deleteConversation(id: Int) {
        execute(authed("/conversations/$id").delete().build())
    }

    suspend fun listMessages(conversationId: Int): List<Message> =
        decode(execute(authed("/chat/$conversationId/messages").get().build()))

    suspend fun listNotifications(): NotificationsResponse =
        decode(execute(authed("/notifications").get().build()))

    suspend fun markNotificationRead(id: Int) {
        execute(authed("/notifications/$id/read").post("{}".toRequestBody(JSON)).build())
    }

    suspend fun markAllNotificationsRead() {
        execute(authed("/notifications/read-all").post("{}".toRequestBody(JSON)).build())
    }

    suspend fun listUploads(): List<UploadOut> =
        decode(execute(authed("/uploads").get().build()))

    suspend fun upload(bytes: ByteArray, filename: String, mime: String): UploadOut {
        val body = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart("file", filename, bytes.toRequestBody(mime.toMediaType()))
            .build()
        return decode(execute(authed("/uploads").post(body).build()))
    }

    /** SSE chat stream. [onEvent] receives parsed JSON objects per event. */
    suspend fun chatStream(request: ChatRequest, onEvent: (JsonObject) -> Unit) =
        streamSse(authed("/chat/completions").post(json.encodeToString(request).toRequestBody(JSON)).build(), onEvent)

    suspend fun regenerate(conversationId: Int, model: String?, onEvent: (JsonObject) -> Unit) {
        val payload = json.encodeToString(RegenRequest(model = model, reasoning_effort = "low"))
            .toRequestBody(JSON)
        streamSse(authed("/chat/$conversationId/regenerate").post(payload).build(), onEvent)
    }

    private suspend fun streamSse(req: Request, onEvent: (JsonObject) -> Unit) =
        withContext(Dispatchers.IO) {
            val call = client.newCall(req)
            activeCall = call
            try {
                call.execute().use { resp ->
                    if (!resp.isSuccessful) {
                        throw IOException("HTTP ${resp.code}: ${resp.body?.string()}")
                    }
                    val source = resp.body?.source() ?: throw IOException("Empty stream")
                    var eventData = StringBuilder()
                    while (true) {
                        val line = source.readUtf8Line() ?: break
                        if (line.isEmpty()) {
                            if (eventData.isNotEmpty()) {
                                val payload = eventData.toString().trim()
                                if (payload.startsWith("data:")) {
                                    val data = payload.removePrefix("data:").trim()
                                    if (data != "[DONE]") {
                                        try {
                                            onEvent(json.parseToJsonElement(data).jsonObject)
                                        } catch (_: Exception) { /* skip malformed */ }
                                    }
                                }
                                eventData = StringBuilder()
                            }
                        } else if (line.startsWith("data:")) {
                            if (eventData.isNotEmpty()) eventData.append('\n')
                            eventData.append(line)
                        }
                    }
                }
            } finally {
                if (activeCall === call) activeCall = null
            }
        }

    suspend fun transcribe(bytes: ByteArray, filename: String): String {
        val body = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart("file", filename, bytes.toRequestBody("audio/wav".toMediaType()))
            .addFormDataPart("language", "en-US")
            .build()
        val raw = execute(authed("/voice/transcribe").post(body).build())
        return json.parseToJsonElement(raw).jsonObject["text"]?.jsonPrimitive?.content ?: ""
    }

    suspend fun speak(text: String, voice: String?): ByteArray {
        val payload = json.encodeToString(SpeakRequest(text, voice)).toRequestBody(JSON)
        val req = authed("/voice/speak").post(payload).build()
        return withContext(Dispatchers.IO) {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) throw IOException("HTTP ${resp.code}")
                resp.body?.bytes() ?: throw IOException("Empty audio")
            }
        }
    }

    fun fileUrl(path: String): String =
        url(path) + "?token=" + java.net.URLEncoder.encode(token, "UTF-8")

    private val JSON = "application/json".toMediaType()
}
