package com.aiserver.app.ui

import androidx.compose.runtime.Composable
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewmodel.compose.LocalViewModelStoreOwner
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import com.aiserver.app.data.Api
import com.aiserver.app.data.ChatRequest
import com.aiserver.app.data.Message
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.serialization.json.jsonPrimitive

class ChatViewModel(private val conversationId: Int) : ViewModel() {

    private val _messages = MutableStateFlow<List<Message>>(emptyList())
    val messages: StateFlow<List<Message>> = _messages

    private val _liveReasoning = MutableStateFlow("")
    val liveReasoning: StateFlow<String> = _liveReasoning

    private val _liveContent = MutableStateFlow("")
    val liveContent: StateFlow<String> = _liveContent

    private val _streaming = MutableStateFlow(false)
    val streaming: StateFlow<Boolean> = _streaming

    private val _error = MutableStateFlow<String?>(null)
    val error: StateFlow<String?> = _error

    init { reload() }

    fun reload() {
        viewModelScope.launch {
            try {
                _messages.value = Api.listMessages(conversationId)
            } catch (e: Exception) {
                _error.value = e.message
            }
        }
    }

    fun send(text: String, attachmentIds: List<Int>, model: String?) {
        if (_streaming.value) return
        viewModelScope.launch {
            _streaming.value = true
            _liveReasoning.value = ""
            _liveContent.value = ""
            _error.value = null
            try {
                Api.chatStream(
                    ChatRequest(
                        conversation_id = conversationId,
                        message = text,
                        model = model,
                        attachments = attachmentIds,
                        reasoning_effort = "low",
                    )
                ) { ev ->
                    ev["delta"]?.jsonPrimitive?.content?.let { _liveContent.value += it }
                    ev["reasoning"]?.jsonPrimitive?.content?.let { _liveReasoning.value += it }
                    ev["error"]?.jsonPrimitive?.content?.let { _error.value = it }
                }
            } catch (e: Exception) {
                _error.value = e.message
            } finally {
                _streaming.value = false
                _liveReasoning.value = ""
                _liveContent.value = ""
                reload()
            }
        }
    }

    companion object {
        fun factory(conversationId: Int) = viewModelFactory {
            initializer { ChatViewModel(conversationId) }
        }
    }
}

@Composable
fun chatViewModel(conversationId: Int): ChatViewModel = viewModel(
    key = "chat_$conversationId",
    factory = ChatViewModel.factory(conversationId),
)
