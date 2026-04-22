#!/usr/bin/env python3
"""
scaffold_pixr.py  —  Ex Machina
Scaffolds the Pixr client repository.

Pixr: photos only. No video. No text posts.
DMs: available, server-side AES-256-GCM encrypted.

Usage:
    python3 scaffold_pixr.py [--root ./pixr]
"""

import argparse, textwrap
from pathlib import Path


def w(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")
    print(f"  + {path}")


def stub(path: Path, comment: str = "") -> None:
    c = comment or path.stem
    w(path, f"// {c}\n" if path.suffix == ".rs" else f"# {c}\n")


CARGO_TOML = """\
[package]
name        = "pixr"
version     = "0.1.0"
edition     = "2021"
description = "Pixr — photo-only client. Rust/Blinc."

[[bin]]
name = "pixr"
path = "src/main.rs"

[dependencies]
# Async runtime
tokio          = { version = "1",    features = ["full"] }

# Raw gRPC — native client, full HTTP/2, server streaming for DMs
tonic          = { version = "0.11", features = ["tls", "tls-roots"] }
prost          = { version = "0.12" }

# Shared auth UI
piercer-auth-ui = { path = "../piercer-auth-ui" }

# Serialisation
serde          = { version = "1",    features = ["derive"] }
serde_json     = { version = "1" }

# Errors / logging
anyhow         = { version = "1" }
thiserror      = { version = "1" }
tracing        = { version = "0.1" }
tracing-subscriber = { version = "0.3", features = ["env-filter"] }

# IDs / time
uuid           = { version = "1",    features = ["v4", "serde"] }
chrono         = { version = "0.4",  features = ["serde"] }

# Image processing (client-side filters, EXIF reading)
image          = { version = "0.25" }
kamadak-exif   = { version = "0.5" }

# Config
config         = { version = "0.14" }

[build-dependencies]
tonic-build = "0.11"
"""

BUILD_RS = """\
fn main() -> Result<(), Box<dyn std::error::Error>> {
    tonic_build::configure()
        .build_client(true)
        .build_server(false)
        .compile(
            &[
                "../piercer-auth-ui/proto/auth.proto",
                "../piercer-auth-ui/proto/shared.proto",
                "proto/pixr.proto",
            ],
            &["../piercer-auth-ui/proto", "proto"],
        )?;
    Ok(())
}
"""

GITIGNORE = """\
/target
Cargo.lock
.env
.env.local
.DS_Store
*.log
"""

ENV_EXAMPLE = """\
# Auth service (raw gRPC)
AUTH_URL=http://localhost:50050

# Pixr service (raw gRPC)
PIXR_URL=http://localhost:50052

RUST_LOG=pixr=debug,tonic=info
"""

MAIN_RS = """\
//! Pixr — Ex Machina
//! Photo-only client. No video. No text posts.

mod app;
mod client;
mod config;
mod navigation;
mod screens;
mod state;

pub mod proto {
    pub mod pixr {
        tonic::include_proto!("piercer.pixr");
    }
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .init();

    let cfg = config::Config::from_env()?;
    let mut app = app::App::init(cfg).await?;

    // TODO: hand off to Blinc runtime
    Ok(())
}
"""

CONFIG_RS = """\
#[derive(Debug, Clone)]
pub struct Config {
    pub auth_url: String,
    pub pixr_url: String,
}

impl Config {
    pub fn from_env() -> anyhow::Result<Self> {
        Ok(Self {
            auth_url: std::env::var("AUTH_URL")
                          .unwrap_or_else(|_| "http://localhost:50050".into()),
            pixr_url: std::env::var("PIXR_URL")
                          .unwrap_or_else(|_| "http://localhost:50052".into()),
        })
    }
}
"""

APP_RS = """\
//! Root app state.

use piercer_auth_ui::{AuthUi, AppIdentity, InitResult};
use crate::{client::PixrClient, config::Config, navigation::Route, state::FeedState};

pub struct App {
    pub route:  Route,
    pub auth:   AuthUi,
    pub client: PixrClient,
    pub feed:   FeedState,
}

impl App {
    pub async fn init(cfg: Config) -> anyhow::Result<Self> {
        let mut auth = AuthUi::new(AppIdentity::Pixr, &cfg.auth_url);
        let client   = PixrClient::connect(&cfg.pixr_url).await?;
        let feed     = FeedState::default();

        let route = match auth.init().await? {
            InitResult::Authenticated(_) => Route::Feed,
            InitResult::NeedsAuth        => Route::Auth,
        };

        Ok(Self { route, auth, client, feed })
    }
}
"""

NAV_RS = """\
//! Client-side navigation.

#[derive(Debug, Clone, PartialEq)]
pub enum Route {
    Auth,
    /// Main photo feed (vertical scroll or grid)
    Feed,
    /// Profile grid — @handle's photos
    Profile { user_id: String },
    /// Single photo viewer
    Photo { photo_id: String },
    /// Upload flow
    Upload,
    /// DMs inbox
    Messages,
    /// Single conversation thread
    Conversation { conversation_id: String },
    /// Settings + Accounts Center
    Settings,
}
"""

STATE_RS = """\
//! Application-level state.

use crate::proto::pixr::PhotoPayload;

#[derive(Debug, Default)]
pub struct FeedState {
    pub photos:      Vec<PhotoPayload>,
    pub next_cursor: Option<String>,
    pub loading:     bool,
    pub error:       Option<String>,
}

impl FeedState {
    pub fn set_loading(&mut self, v: bool)       { self.loading = v; }
    pub fn has_more(&self) -> bool               { self.next_cursor.is_some() }

    pub fn append_page(&mut self, photos: Vec<PhotoPayload>, next_cursor: String) {
        self.photos.extend(photos);
        self.next_cursor = if next_cursor.is_empty() { None } else { Some(next_cursor) };
        self.loading = false;
    }
}

#[derive(Debug, Default)]
pub struct MessagesState {
    pub conversations: Vec<String>,  // conversation_ids
    pub loading:       bool,
}
"""

CLIENT_RS = """\
//! Pixr gRPC client — raw tonic Channel over HTTP/2.
//!
//! DM streaming uses server-side streaming:
//! Client sends a DM, server streams back new DMs in the conversation.
//! This is a server-push pattern — the client keeps a long-lived
//! server stream open per active conversation.
//!
//! Note on DM encryption:
//! The server encrypts DMs at rest with AES-256-GCM (SSE).
//! The ciphertext never leaves the server in raw form.
//! The client sends and receives plaintext over the TLS connection.
//! This is different from 24's E2EE — the server CAN read Pixr DMs.
//! This is disclosed in the Pixr privacy policy.

use anyhow::Result;
use tonic::transport::Channel;
use crate::proto::pixr::{
    pixr_service_client::PixrServiceClient,
    FeedRequest, FeedResponse,
    GridRequest, GridResponse,
    LikeRequest, LikeResponse,
    CommentRequest, CommentResponse,
    CommentsRequest, CommentsResponse,
    SendDmRequest, SendDmResponse,
    DmHistoryRequest, DmHistoryResponse,
    DmPayload,
};

pub struct PixrClient {
    inner: PixrServiceClient<Channel>,
}

impl PixrClient {
    pub async fn connect(url: &str) -> Result<Self> {
        let channel = Channel::from_shared(url.to_string())?
            .connect()
            .await?;
        Ok(Self { inner: PixrServiceClient::new(channel) })
    }

    // ── Feed ─────────────────────────────────────────────────────────────────

    pub async fn get_feed(
        &mut self,
        user_id: &str,
        cursor: Option<&str>,
        limit: i32,
    ) -> Result<FeedResponse> {
        Ok(self.inner.get_feed(FeedRequest {
            user_id: user_id.into(),
            cursor:  cursor.unwrap_or("").into(),
            limit,
        }).await?.into_inner())
    }

    pub async fn get_profile_grid(
        &mut self,
        user_id:   &str,
        viewer_id: &str,
        cursor:    Option<&str>,
        limit:     i32,
    ) -> Result<GridResponse> {
        Ok(self.inner.get_profile_grid(GridRequest {
            user_id:   user_id.into(),
            viewer_id: viewer_id.into(),
            cursor:    cursor.unwrap_or("").into(),
            limit,
        }).await?.into_inner())
    }

    // ── Engagement ────────────────────────────────────────────────────────────

    pub async fn like_photo(&mut self, user_id: &str, photo_id: &str) -> Result<LikeResponse> {
        Ok(self.inner.like_photo(LikeRequest {
            user_id:  user_id.into(),
            photo_id: photo_id.into(),
        }).await?.into_inner())
    }

    pub async fn post_comment(
        &mut self,
        photo_id: &str, author_id: &str, text: &str,
    ) -> Result<CommentResponse> {
        Ok(self.inner.post_comment(CommentRequest {
            photo_id:  photo_id.into(),
            author_id: author_id.into(),
            text:      text.into(),
        }).await?.into_inner())
    }

    // ── DMs (SSE — server encrypts at rest) ───────────────────────────────────

    pub async fn send_dm(
        &mut self,
        sender_id:    &str,
        recipient_id: &str,
        text:         &str,
    ) -> Result<SendDmResponse> {
        Ok(self.inner.send_dm(SendDmRequest {
            sender_id:    sender_id.into(),
            recipient_id: recipient_id.into(),
            plaintext:    text.into(),
        }).await?.into_inner())
    }

    pub async fn get_dm_history(
        &mut self,
        user_id:         &str,
        conversation_id: &str,
        cursor:          Option<&str>,
        limit:           i32,
    ) -> Result<DmHistoryResponse> {
        Ok(self.inner.get_dm_history(DmHistoryRequest {
            user_id:         user_id.into(),
            conversation_id: conversation_id.into(),
            cursor:          cursor.unwrap_or("").into(),
            limit,
        }).await?.into_inner())
    }

    /// Server streaming — keeps a long-lived stream open for incoming DMs.
    /// One stream per active conversation.
    pub async fn stream_incoming_dms(
        &mut self,
        outgoing: impl futures::Stream<Item = SendDmRequest> + Send + 'static,
    ) -> Result<tonic::Streaming<DmPayload>> {
        Ok(self.inner.stream_dms(tonic::Request::new(outgoing))
            .await?.into_inner())
    }
}
"""

FEED_SCREEN_RS = """\
//! Feed screen — photo feed (vertical scroll or grid toggle).
//!
//! Two view modes toggled by the user:
//!   SCROLL — full-width photos, one at a time, vertical scroll
//!   GRID   — 3-column square grid (same as profile grid)
//!
//! Filters are applied client-side in real time via Blinc's GPU pipeline.
//! Original photo is never modified — filters are render-time transforms only.

use crate::{client::PixrClient, proto::pixr::PhotoPayload, state::FeedState};

#[derive(Debug, Clone, PartialEq)]
pub enum FeedViewMode { Scroll, Grid }

pub struct FeedScreen {
    pub view_mode: FeedViewMode,
}

impl Default for FeedScreen {
    fn default() -> Self { Self { view_mode: FeedViewMode::Scroll } }
}

impl FeedScreen {
    pub async fn on_enter(
        client:  &mut PixrClient,
        state:   &mut FeedState,
        user_id: &str,
    ) -> anyhow::Result<()> {
        state.set_loading(true);
        let page = client.get_feed(user_id, None, 20).await?;
        state.append_page(page.photos, page.next_cursor);
        Ok(())
    }

    pub async fn load_more(
        client:  &mut PixrClient,
        state:   &mut FeedState,
        user_id: &str,
    ) -> anyhow::Result<()> {
        if state.loading || !state.has_more() { return Ok(()); }
        state.set_loading(true);
        let page = client.get_feed(user_id, state.next_cursor.as_deref(), 20).await?;
        state.append_page(page.photos, page.next_cursor);
        Ok(())
    }

    pub fn toggle_view(&mut self) {
        self.view_mode = match self.view_mode {
            FeedViewMode::Scroll => FeedViewMode::Grid,
            FeedViewMode::Grid   => FeedViewMode::Scroll,
        };
    }
}
"""

UPLOAD_SCREEN_RS = """\
//! Upload screen — photo upload flow.
//!
//! Flow:
//!   1. User picks photo from gallery or camera
//!   2. Client-side filter preview (GPU, non-destructive)
//!   3. EXIF extraction (camera, location if permitted)
//!   4. Upload to S3 via presigned URL
//!   5. FinalizeUpload RPC
//!   6. Navigate back to feed
//!
//! Filters are applied on the server-side copy too, so CDN serves
//! the filtered version. The original is retained in S3 for the user's
//! non-destructive edit history.

use crate::client::PixrClient;

#[derive(Debug, Default)]
pub struct UploadScreenState {
    pub photo_path:  Option<std::path::PathBuf>,
    pub caption:     String,
    pub tags:        Vec<String>,
    pub filter:      PhotoFilter,
    pub include_exif: bool,
    pub loading:     bool,
    pub error:       Option<String>,
}

/// Available photo filters (applied GPU-side in Blinc).
#[derive(Debug, Clone, PartialEq, Default)]
pub enum PhotoFilter {
    #[default]
    None,
    Warm,       // warm shadows, lifted highlights
    Cool,       // cooler tones, desaturated slightly
    Film,       // grain overlay, halation, lifted blacks
    Fade,       // matte look, reduced contrast
    Mono,       // black and white
    Vivid,      // boosted saturation + contrast
}

impl PhotoFilter {
    pub fn label(&self) -> &'static str {
        match self {
            Self::None  => "Original",
            Self::Warm  => "Warm",
            Self::Cool  => "Cool",
            Self::Film  => "Film",
            Self::Fade  => "Fade",
            Self::Mono  => "Mono",
            Self::Vivid => "Vivid",
        }
    }

    pub fn all() -> &'static [PhotoFilter] {
        &[Self::None, Self::Warm, Self::Cool, Self::Film, Self::Fade, Self::Mono, Self::Vivid]
    }
}
"""

MESSAGES_SCREEN_RS = """\
//! Messages screen — DMs inbox.
//!
//! Layout:
//!   Screen
//!     ├── Header "Messages"
//!     └── ConversationList
//!           └── ConversationRow (per conversation)
//!                 ├── Avatar
//!                 ├── @handle
//!                 ├── Preview (last message, truncated, SSE encrypted on server)
//!                 └── Timestamp
//!
//! Note: messages are server-side encrypted (AES-256-GCM).
//! The server can decrypt — this is a convenience feature, not a secure channel.
//! For secure comms, use 24's E2EE DMs.

use crate::{client::PixrClient, state::MessagesState};

pub struct MessagesScreen;

impl MessagesScreen {
    pub async fn on_enter(
        _client: &mut PixrClient,
        _state:  &mut MessagesState,
        _user_id: &str,
    ) -> anyhow::Result<()> {
        // TODO: load conversations list
        Ok(())
    }
}
"""

CONVERSATION_SCREEN_RS = """\
//! Conversation screen — single DM thread.
//!
//! Layout:
//!   Screen
//!     ├── Header (@handle, avatar)
//!     ├── MessageList (bottom-anchored, newest at bottom)
//!     │     └── MessageBubble (per message)
//!     │           ├── sent:     right-aligned, accent bg
//!     │           └── received: left-aligned, surface bg
//!     └── ComposeBar
//!           ├── TextInput (expandable, max 5 lines)
//!           └── SendButton
//!
//! Streaming: one bidirectional gRPC stream kept open per conversation.
//! Incoming messages arrive via the server push half of the stream.

use crate::client::PixrClient;
use crate::proto::pixr::DmPayload;

pub struct ConversationScreenState {
    pub conversation_id: String,
    pub messages:        Vec<DmPayload>,
    pub compose_text:    String,
    pub loading:         bool,
}

impl ConversationScreenState {
    pub fn new(conversation_id: String) -> Self {
        Self {
            conversation_id,
            messages:     Vec::new(),
            compose_text: String::new(),
            loading:      false,
        }
    }

    pub fn set_compose_text(&mut self, v: String) { self.compose_text = v; }

    pub fn can_send(&self) -> bool {
        !self.compose_text.trim().is_empty() && !self.loading
    }

    pub async fn send(
        &mut self,
        client:    &mut PixrClient,
        sender_id: &str,
        recipient_id: &str,
    ) -> anyhow::Result<()> {
        if !self.can_send() { return Ok(()); }
        let text = std::mem::take(&mut self.compose_text);
        self.loading = true;
        client.send_dm(sender_id, recipient_id, &text).await?;
        self.loading = false;
        Ok(())
    }
}
"""

README = """\
# pixr

> Ex Machina — Private & Confidential
> Photo-only client. Rust/Blinc.

## What Pixr is

Photos. That's it. No video, no text posts.
The grid IS the identity — your profile grid is who you are on Pixr.

## DMs

Pixr has DMs — server-side AES-256-GCM encrypted.
The server can decrypt if legally required. This is disclosed in the privacy policy.
For genuinely secure messaging, use 24's E2EE DMs.

## gRPC transport

Raw gRPC over HTTP/2 via `tonic::Channel`. Not gRPC-Web.
DM streaming uses bidirectional streaming — one stream per active conversation.

## Auth

Handled by `piercer-auth-ui`, themed with Pixr's palette:
`#F7F4EF` warm off-white + `#C17B2F` deep amber.

## Structure

```
proto/           pixr.proto
src/
  main.rs        Entry point
  app.rs         Root state
  config.rs      ENV config
  navigation.rs  Route enum (includes Messages, Conversation)
  state.rs       FeedState, MessagesState
  client.rs      Raw gRPC client — feed, likes, comments, DM stream
  screens/
    feed.rs      Photo feed + grid toggle, GPU filters
    upload.rs    Upload flow — filter, EXIF, S3, finalize
    profile.rs   Profile grid
    messages.rs  DMs inbox
    conversation.rs  Single conversation + streaming
```

## Quick start

```bash
cp .env.example .env
sudo apt-get install -y protobuf-compiler
cp ../piercer-core/proto/pixr.proto proto/
cargo check
```

## IP Notice

Proprietary software — Ex Machina. All rights reserved.
"""


def scaffold(root: Path) -> None:
    print(f"\n⚡ Scaffolding Pixr → {root}\n")

    w(root / "Cargo.toml",   CARGO_TOML)
    w(root / "build.rs",     BUILD_RS)
    w(root / ".gitignore",   GITIGNORE)
    w(root / ".env.example", ENV_EXAMPLE)
    w(root / "README.md",    README)

    stub(root / "proto" / "pixr.proto",
         "Copy from piercer-core/proto/pixr.proto")

    w(root / "src" / "main.rs",       MAIN_RS)
    w(root / "src" / "config.rs",     CONFIG_RS)
    w(root / "src" / "app.rs",        APP_RS)
    w(root / "src" / "navigation.rs", NAV_RS)
    w(root / "src" / "state.rs",      STATE_RS)
    w(root / "src" / "client.rs",     CLIENT_RS)

    w(root / "src" / "screens" / "mod.rs",
      "pub mod feed;\npub mod upload;\npub mod profile;\npub mod messages;\npub mod conversation;\n")
    w(root / "src" / "screens" / "feed.rs",         FEED_SCREEN_RS)
    w(root / "src" / "screens" / "upload.rs",       UPLOAD_SCREEN_RS)
    w(root / "src" / "screens" / "messages.rs",     MESSAGES_SCREEN_RS)
    w(root / "src" / "screens" / "conversation.rs", CONVERSATION_SCREEN_RS)
    stub(root / "src" / "screens" / "profile.rs",   "Pixr profile grid screen")

    stub(root / "tests" / "feed_tests.rs",         "Feed tests")
    stub(root / "tests" / "dm_tests.rs",           "DM stream tests")

    print(f"\n── Done. {root}\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="./pixr")
    args = parser.parse_args()
    scaffold(Path(args.root).resolve())


if __name__ == "__main__":
    main()
