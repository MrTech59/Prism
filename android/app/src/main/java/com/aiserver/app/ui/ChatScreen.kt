package com.aiserver.app.ui

import android.Manifest
import android.net.Uri
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.aiserver.app.data.Api
import com.aiserver.app.data.AttachmentMeta
import com.aiserver.app.data.Message
import com.aiserver.app.data.ModelsResponse
import com.aiserver.app.data.UploadOut
import com.aiserver.app.data.VoicesResponse
import com.aiserver.app.voice.AudioRecorder
import com.aiserver.app.voice.TtsPlayer
import kotlinx.coroutines.launch

private val BubbleUser = Color(0xFF2F2F2F)
private val BubbleAi = Color(0xFF2F2F2F)
private val Muted = Color(0xFF8E8E8E)

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ChatScreen(conversationId: Int, onBack: () -> Unit) {
    val vm = chatViewModel(conversationId)
    val messages by vm.messages.collectAsState()
    val liveReasoning by vm.liveReasoning.collectAsState()
    val liveContent by vm.liveContent.collectAsState()
    val streaming by vm.streaming.collectAsState()
    val error by vm.error.collectAsState()

    var text by remember { mutableStateOf("") }
    var pending by remember { mutableStateOf<List<UploadOut>>(emptyList()) }
    var models by remember { mutableStateOf<ModelsResponse?>(null) }
    var voices by remember { mutableStateOf<VoicesResponse?>(null) }
    var selectedModel by remember { mutableStateOf<String?>(null) }
    var selectedVoice by remember { mutableStateOf<String?>(null) }
    var autoSpeak by remember { mutableStateOf(false) }
    var showLibrary by remember { mutableStateOf(false) }
    var modelMenu by remember { mutableStateOf(false) }
    var voiceMenu by remember { mutableStateOf(false) }
    var micState by remember { mutableStateOf<AudioRecorder?>(null) }
    var recording by remember { mutableStateOf(false) }

    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val listState = rememberLazyListState()

    LaunchedEffect(Unit) {
        try { models = Api.listModels() } catch (_: Exception) {}
        try { voices = Api.listVoices() } catch (_: Exception) {}
        selectedModel = models?.default
        selectedVoice = voices?.default?.substringAfterLast('/')?.removeSuffix(".onnx")
    }

    // Auto-speak: enqueue sentences as they stream
    var spokenUpTo by remember { mutableStateOf(0) }
    LaunchedEffect(liveContent, autoSpeak) {
        if (!autoSpeak) return@LaunchedEffect
        val ready = extractSentences(liveContent, spokenUpTo)
        for (s in ready.first) TtsPlayer.enqueue(s, selectedVoice)
        spokenUpTo = ready.second
    }
    LaunchedEffect(streaming) {
        if (!streaming) {
            if (autoSpeak && liveContent.isNotEmpty()) {
                TtsPlayer.enqueue(liveContent.substring(spokenUpTo), selectedVoice)
            }
            spokenUpTo = 0
        }
    }

    // Scroll to bottom on new content
    LaunchedEffect(messages.size, liveContent.length) {
        val last = (messages.size - 1).coerceAtLeast(0)
        if (messages.isNotEmpty() || liveContent.isNotEmpty()) {
            listState.animateScrollToItem(last + if (streaming) 1 else 0)
        }
    }

    val micPermission = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            val rec = AudioRecorder()
            rec.start()
            micState = rec
            recording = true
        }
    }

    fun pickFiles(uris: List<Uri>, isImage: Boolean) {
        scope.launch {
            for (uri in uris) {
                try {
                    val name = uri.lastPathSegment ?: "file"
                    val mime = context.contentResolver.getType(uri) ?: "application/octet-stream"
                    if (isImage && !mime.startsWith("image/")) continue
                    val bytes = context.contentResolver.openInputStream(uri)?.use { it.readBytes() }
                        ?: continue
                    val up = Api.upload(bytes, name, mime)
                    pending = pending + up
                } catch (_: Exception) { }
            }
        }
    }

    val imagePicker = rememberLauncherForActivityResult(
        ActivityResultContracts.GetMultipleContents()
    ) { uris -> pickFiles(uris, isImage = true) }

    val docPicker = rememberLauncherForActivityResult(
        ActivityResultContracts.OpenMultipleDocuments()
    ) { uris -> pickFiles(uris, isImage = false) }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("Chat", maxLines = 1) },
                navigationIcon = {
                    IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, "Back") }
                },
                actions = {
                    // Model picker
                    Box {
                        TextButton(onClick = { modelMenu = true }) {
                            Text(models?.let { m ->
                                m.models.firstOrNull { it.id == selectedModel }?.let { "${it.role}: ${it.id.substringAfter('/').take(18)}" }
                                    ?: "model"
                            } ?: "model", fontSize = 12.sp)
                        }
                        DropdownMenu(modelMenu, { modelMenu = false }) {
                            models?.models?.forEach { m ->
                                DropdownMenuItem(
                                    text = { Text("${m.role}: ${m.id}", fontSize = 12.sp) },
                                    onClick = { selectedModel = m.id; modelMenu = false },
                                )
                            }
                        }
                    }
                    // Voice picker
                    if ((voices?.voices?.size ?: 0) > 1) {
                        Box {
                            TextButton(onClick = { voiceMenu = true }) {
                                Text(selectedVoice ?: "voice", fontSize = 12.sp)
                            }
                            DropdownMenu(voiceMenu, { voiceMenu = false }) {
                                voices?.voices?.forEach { v ->
                                    val name = v.substringAfterLast('/').removeSuffix(".onnx")
                                    DropdownMenuItem(
                                        text = { Text(name, fontSize = 12.sp) },
                                        onClick = { selectedVoice = v; voiceMenu = false },
                                    )
                                }
                            }
                        }
                    }
                    // Auto-speak toggle
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text("auto", fontSize = 11.sp, color = Muted)
                        Switch(checked = autoSpeak, onCheckedChange = { autoSpeak = it }, modifier = Modifier.height(24.dp))
                    }
                },
            )
        },
        bottomBar = {
            Surface(tonalElevation = 2.dp) {
                Column {
                    if (pending.isNotEmpty()) {
                        Row(
                            Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 8.dp, vertical = 4.dp),
                            horizontalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            pending.forEach { up ->
                                AssistChip(
                                    onClick = { pending = pending - up },
                                    label = { Text(up.filename.take(20), fontSize = 11.sp) },
                                    leadingIcon = {
                                        if (up.mime.startsWith("image/")) {
                                            AsyncImage(model = Api.fileUrl(up.url), contentDescription = null, modifier = Modifier.size(20.dp).clip(CircleShape))
                                        }
                                    },
                                )
                            }
                        }
                    }
                    Row(
                        Modifier.fillMaxWidth().padding(horizontal = 8.dp, vertical = 6.dp),
                        verticalAlignment = Alignment.Bottom,
                    ) {
                        IconButton(onClick = { imagePicker.launch("image/*") }) {
                            Icon(Icons.Default.Image, "Image")
                        }
                        IconButton(onClick = { docPicker.launch(arrayOf("*/*")) }) {
                            Icon(Icons.Default.Description, "File")
                        }
                        IconButton(onClick = { showLibrary = true }) {
                            Icon(Icons.Default.Folder, "Library")
                        }
                        OutlinedTextField(
                            value = text,
                            onValueChange = { text = it },
                            modifier = Modifier.weight(1f),
                            placeholder = { Text("Message…") },
                            maxLines = 4,
                            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Send),
                        )
                        // Mic
                        IconButton(onClick = {
                            if (recording) {
                                val wav = micState?.stop()
                                recording = false
                                micState = null
                                if (wav != null) {
                                    scope.launch {
                                        try {
                                            val t = Api.transcribe(wav, "speech.wav")
                                            if (t.isNotBlank()) text = if (text.isBlank()) t else "$text $t"
                                        } catch (_: Exception) { }
                                    }
                                }
                            } else {
                                micPermission.launch(Manifest.permission.RECORD_AUDIO)
                            }
                        }) {
                            Icon(
                                if (recording) Icons.Default.FiberManualRecord else Icons.Default.Mic,
                                "Mic",
                                tint = if (recording) Color(0xFFC0392B) else MaterialTheme.colorScheme.onSurface,
                            )
                        }
                        IconButton(
                            enabled = !streaming && (text.isNotBlank() || pending.isNotEmpty()),
                            onClick = {
                                val msg = text.trim()
                                val ids = pending.map { it.id }
                                text = ""
                                pending = emptyList()
                                vm.send(msg, ids, selectedModel)
                            },
                        ) { Icon(Icons.AutoMirrored.Filled.Send, "Send") }
                    }
                }
            }
        },
    ) { padding ->
        LazyColumn(
            state = listState,
            modifier = Modifier.fillMaxSize().padding(padding),
            contentPadding = PaddingValues(vertical = 8.dp),
        ) {
            items(messages, key = { it.id }) { m ->
                MessageBubble(m, selectedVoice)
                HorizontalDivider(color = Color(0xFF2A2A2A))
            }
            if (streaming || liveContent.isNotEmpty() || liveReasoning.isNotEmpty()) {
                item {
                    StreamingBubble(liveReasoning, liveContent)
                }
            }
            error?.let {
                item {
                    Text(
                        "Error: $it",
                        color = MaterialTheme.colorScheme.error,
                        modifier = Modifier.padding(12.dp),
                    )
                }
            }
        }
    }

    if (showLibrary) {
        LibraryDialog(
            onDismiss = { showLibrary = false },
            onPick = { up -> pending = pending + up; showLibrary = false },
        )
    }
}

@Composable
fun MessageBubble(m: Message, voice: String?) {
    val isUser = m.role == "user"
    Row(
        Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Box(
            Modifier.size(28.dp).clip(CircleShape).background(
                if (isUser) Color(0xFF5436DA) else Color(0xFF10A37F)
            ),
            contentAlignment = Alignment.Center,
        ) { Text(if (isUser) "U" else "AI", fontSize = 12.sp, color = Color.White) }
        Column(Modifier.weight(1f)) {
            if (m.attachments.isNotEmpty()) {
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.padding(bottom = 4.dp)) {
                    m.attachments.forEach { a -> AttachmentChip(a) }
                }
            }
            if (isUser) {
                Text(m.content, color = Color(0xFFECECEC), fontSize = 15.sp)
            } else {
                MarkdownText(m.content)
                TextButton(onClick = { TtsPlayer.enqueue(m.content, voice) }) {
                    Text("🔊", fontSize = 14.sp)
                }
            }
        }
    }
}

@Composable
fun StreamingBubble(reasoning: String, content: String) {
    Row(
        Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 8.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Box(
            Modifier.size(28.dp).clip(CircleShape).background(Color(0xFF10A37F)),
            contentAlignment = Alignment.Center,
        ) { Text("AI", fontSize = 12.sp, color = Color.White) }
        Column(Modifier.weight(1f)) {
            if (reasoning.isNotEmpty()) {
                Text(
                    reasoning.take(600),
                    color = Muted,
                    fontSize = 12.sp,
                    maxLines = 4,
                )
            }
            if (content.isEmpty() && reasoning.isEmpty()) {
                Text("Thinking…", color = Muted)
            } else {
                MarkdownText(content.ifEmpty { "…" })
            }
        }
    }
}

@Composable
fun AttachmentChip(a: AttachmentMeta) {
    if (a.mime.startsWith("image/")) {
        AsyncImage(
            model = Api.fileUrl(a.url),
            contentDescription = a.filename,
            modifier = Modifier.size(64.dp).clip(RoundedCornerShape(8.dp)),
        )
    } else {
        Surface(shape = RoundedCornerShape(8.dp), color = Color(0xFF2A2A2A)) {
            Text("📄 ${a.filename.take(24)}", fontSize = 11.sp, modifier = Modifier.padding(6.dp))
        }
    }
}

@Composable
fun LibraryDialog(onDismiss: () -> Unit, onPick: (UploadOut) -> Unit) {
    var items by remember { mutableStateOf<List<UploadOut>>(emptyList()) }
    val scope = rememberCoroutineScope()
    LaunchedEffect(Unit) {
        try { items = Api.listUploads() } catch (_: Exception) {}
    }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Attachment Library") },
        text = {
            LazyColumn(Modifier.heightIn(max = 420.dp)) {
                items(items, key = { it.id }) { up ->
                    ListItem(
                        headlineContent = { Text(up.filename, fontSize = 13.sp) },
                        leadingContent = {
                            if (up.mime.startsWith("image/")) {
                                AsyncImage(
                                    model = Api.fileUrl(up.url),
                                    contentDescription = null,
                                    modifier = Modifier.size(40.dp).clip(RoundedCornerShape(6.dp)),
                                )
                            } else {
                                Text("📄", fontSize = 20.sp)
                            }
                        },
                        modifier = Modifier.clickable { onPick(up) },
                    )
                }
            }
        },
        confirmButton = { TextButton(onClick = onDismiss) { Text("Close") } },
    )
}

private fun extractSentences(text: String, from: Int): Pair<List<String>, Int> {
    val out = mutableListOf<String>()
    val re = Regex("[^.!?\\n]+[.!?]+(?=\\s|$)")
    var next = from
    for (m in re.findAll(text)) {
        if (m.range.first < from) continue
        out.add(m.value)
        next = m.range.last + 1
    }
    return out to next
}
