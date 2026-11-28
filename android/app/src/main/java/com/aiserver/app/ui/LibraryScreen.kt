package com.aiserver.app.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Description
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.aiserver.app.data.Api
import com.aiserver.app.data.AttachmentBus
import com.aiserver.app.data.UploadOut
import kotlinx.coroutines.launch

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun LibraryScreen(pickMode: Boolean, onBack: () -> Unit) {
    var items by remember { mutableStateOf<List<UploadOut>>(emptyList()) }
    var loading by remember { mutableStateOf(true) }
    var preview by remember { mutableStateOf<UploadOut?>(null) }
    val scope = rememberCoroutineScope()

    fun refresh() {
        scope.launch {
            loading = true
            items = try { Api.listUploads() } catch (_: Exception) { emptyList() }
            loading = false
        }
    }
    LaunchedEffect(Unit) { refresh() }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(if (pickMode) "Attach from library" else "Attachment library") },
                navigationIcon = {
                    IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, "Back") }
                },
            )
        },
    ) { padding ->
        when {
            loading -> Box(Modifier.fillMaxSize().padding(padding), contentAlignment = Alignment.Center) {
                CircularProgressIndicator()
            }
            items.isEmpty() -> Box(Modifier.fillMaxSize().padding(padding), contentAlignment = Alignment.Center) {
                Text("No uploads yet", color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            else -> LazyVerticalGrid(
                columns = GridCells.Fixed(3),
                modifier = Modifier.fillMaxSize().padding(padding),
                contentPadding = PaddingValues(8.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                items(items, key = { it.id }) { up ->
                    Column(
                        Modifier
                            .clip(RoundedCornerShape(12.dp))
                            .background(MaterialTheme.colorScheme.surfaceVariant)
                            .clickable {
                                if (pickMode) {
                                    AttachmentBus.picked.value = up
                                    onBack()
                                } else {
                                    preview = up
                                }
                            },
                    ) {
                        if (up.mime.startsWith("image/")) {
                            AsyncImage(
                                model = Api.fileUrl(up.url),
                                contentDescription = up.filename,
                                contentScale = ContentScale.Crop,
                                modifier = Modifier.fillMaxWidth().aspectRatio(1f),
                            )
                        } else {
                            Box(
                                Modifier.fillMaxWidth().aspectRatio(1f),
                                contentAlignment = Alignment.Center,
                            ) {
                                Icon(
                                    Icons.Default.Description,
                                    null,
                                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                                    modifier = Modifier.size(32.dp),
                                )
                            }
                        }
                        Text(
                            up.filename,
                            fontSize = 11.sp,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.padding(6.dp),
                        )
                    }
                }
            }
        }
    }

    preview?.let { up ->
        AlertDialog(
            onDismissRequest = { preview = null },
            title = { Text(up.filename, maxLines = 1, overflow = TextOverflow.Ellipsis) },
            text = {
                Column {
                    Text("${up.mime} · ${up.size / 1024} KB", style = MaterialTheme.typography.bodySmall)
                    if (up.mime.startsWith("image/")) {
                        Spacer(Modifier.height(8.dp))
                        AsyncImage(
                            model = Api.fileUrl(up.url),
                            contentDescription = up.filename,
                            modifier = Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp)),
                        )
                    }
                }
            },
            confirmButton = { TextButton(onClick = { preview = null }) { Text("Close") } },
        )
    }
}
