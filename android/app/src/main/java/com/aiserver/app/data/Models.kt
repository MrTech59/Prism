package com.aiserver.app.data

import kotlinx.serialization.Serializable

@Serializable
data class Conversation(
    val id: Int,
    val title: String,
    val created_at: String = "",
    val updated_at: String = "",
)

@Serializable
data class AttachmentMeta(
    val id: Int,
    val filename: String,
    val mime: String,
    val size: Int,
    val url: String,
)

@Serializable
data class Message(
    val id: Int,
    val role: String,
    val content: String,
    val model: String? = null,
    val created_at: String = "",
    val attachments: List<AttachmentMeta> = emptyList(),
)

@Serializable
data class ChatRequest(
    val conversation_id: Int? = null,
    val message: String,
    val model: String? = null,
    val temperature: Float = 0.7f,
    val stream: Boolean = true,
    val reasoning_effort: String? = null,
    val attachments: List<Int> = emptyList(),
    val edit_message_id: Int? = null,
)

@Serializable
data class ModelEntry(val id: String, val role: String)

@Serializable
data class ModelsResponse(
    val default: String,
    val vision: String? = null,
    val models: List<ModelEntry>,
)

@Serializable
data class UploadOut(
    val id: Int,
    val filename: String,
    val mime: String,
    val size: Int,
    val url: String,
)

@Serializable
data class VoicesResponse(
    val voices: List<String> = emptyList(),
    val default: String = "",
)

@Serializable
data class SpeakRequest(val text: String, val voice: String? = null)

@Serializable
data class RegenRequest(val model: String? = null, val reasoning_effort: String? = null)

@Serializable
data class ServerSettings(
    val primary_model: String,
    val secondary_model: String? = null,
    val nim_key_set: Boolean = false,
)

@Serializable
data class ServerSettingsIn(
    val primary_model: String? = null,
    val secondary_model: String? = null,
    val api_key: String? = null,
)

@Serializable
data class AvailableModels(
    val models: List<String> = emptyList(),
    val key_source: String = "",
)

@Serializable
data class CredentialsIn(val username: String, val password: String)

@Serializable
data class PairIn(val code: String)

@Serializable
data class LoginRequestItem(
    val id: String,
    val created_at: String = "",
)

@Serializable
data class LoginRequestsResponse(
    val requests: List<LoginRequestItem> = emptyList(),
)

@Serializable
data class AuthUser(
    val id: Int? = null,
    val username: String = "",
    val role: String = "user",
)

@Serializable
data class AuthResponse(
    val ok: Boolean = false,
    val token: String = "",
    val user: AuthUser = AuthUser(),
)

@Serializable
data class MeResponse(val user: AuthUser = AuthUser())

@Serializable
data class NotificationItem(
    val id: Int,
    val kind: String = "",
    val title: String = "",
    val body: String = "",
    val conversation_id: Int? = null,
    val created_at: String = "",
    val read: Int = 0,
)

@Serializable
data class NotificationsResponse(
    val unread: Int = 0,
    val items: List<NotificationItem> = emptyList(),
)

/** Bridges the full-screen attachment library back to the chat composer. */
object AttachmentBus {
    val picked = kotlinx.coroutines.flow.MutableStateFlow<UploadOut?>(null)
}

/** Holds text shared into the app (ACTION_SEND) until a chat picks it up. */
object ShareBus {
    var pending: String? = null
}
