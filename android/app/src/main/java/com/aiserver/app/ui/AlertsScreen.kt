package com.aiserver.app.ui

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.aiserver.app.data.Api
import com.aiserver.app.data.NotificationItem
import kotlinx.coroutines.launch

/** Full-page notifications list (replaces the old dialog). */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun AlertsScreen(onBack: () -> Unit, onOpen: (Int) -> Unit, tabs: TabActions) {
    var notifications by remember { mutableStateOf<List<NotificationItem>>(emptyList()) }
    var error by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    fun refresh() {
        scope.launch {
            try {
                notifications = Api.listNotifications().items
                BadgeState.unread = notifications.count { it.read == 0 }
            } catch (e: Exception) {
                error = e.message
            }
        }
    }

    LaunchedEffect(Unit) { refresh() }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("Alerts") },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back")
                    }
                },
                actions = {
                    TextButton(onClick = {
                        scope.launch {
                            try { Api.markAllNotificationsRead() } catch (_: Exception) { }
                            refresh()
                        }
                    }) { Text("Mark all read") }
                },
            )
        },
        bottomBar = { PrismBottomBar("alerts", tabs) },
    ) { padding ->
        Column(Modifier.fillMaxSize().padding(padding)) {
            error?.let {
                Text(
                    it,
                    color = MaterialTheme.colorScheme.error,
                    modifier = Modifier.padding(16.dp),
                )
            }
            if (notifications.isEmpty() && error == null) {
                Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                    Text(
                        "No notifications",
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            } else {
                LazyColumn(Modifier.fillMaxSize()) {
                    items(notifications, key = { it.id }) { n ->
                        Column(
                            Modifier
                                .fillMaxWidth()
                                .clickable(enabled = n.conversation_id != null) {
                                    scope.launch {
                                        try { Api.markNotificationRead(n.id) } catch (_: Exception) { }
                                        n.conversation_id?.let(onOpen)
                                        refresh()
                                    }
                                }
                                .padding(horizontal = 16.dp, vertical = 12.dp),
                        ) {
                            Text(
                                n.title,
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = if (n.read == 0) FontWeight.Bold
                                else FontWeight.Normal,
                            )
                            if (n.body.isNotBlank()) {
                                Text(
                                    n.body,
                                    style = MaterialTheme.typography.bodyMedium,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    maxLines = 4,
                                )
                            }
                            Text(
                                n.created_at,
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                        HorizontalDivider()
                    }
                }
            }
        }
    }
}
