import Foundation

// Codable mirrors of the local dashboard API (http://127.0.0.1:8765). Every field is
// optional so a partial/!!null payload never fails decoding. Property names match the
// JSON keys (snake_case) so no keyDecodingStrategy is needed.

struct PowerDTO: Codable {
    var external_connected: Bool?
    var charging: Bool?
    var capacity: Int?
    var amperage_ma: Int?
    var adapter_watts: Int?
    var draining_on_ac: Bool?
    var adequate: Bool?
}

struct ScratchDTO: Codable {
    var name: String?
    var connected: Bool?
    var path: String?
    var free_gb: Double?         // free + the working files (cleanup recycles them each item)
    var disk_free_gb: Double?    // what the disk reports right now, those files still on it
    var source: String?
}

struct ProgressDTO: Codable {
    var stage: String?
    var ep: String?
    var notches: [Double]?    // topaz: segment boundaries as 0..1 fractions (progress-bar ticks)
    var seg_done: Int?        // topaz: fully-encoded segment count (drives the tiny flash)
    var seg_total: Int?
    var seg_eta_secs: Double? // topaz: eta for the CURRENT segment (windowed rate)
    var seg_secs: Double?     // topaz: that segment's PROJECTED TOTAL = time already spent in it +
                              // its remaining eta. Gating on this instead of the remainder keeps the
                              // countdown from vanishing exactly as the segment finishes.
    var preset: String?
    var pct: Int?
    var ep_secs_done: Double?
    var ep_secs_total: Double?
    var eta_secs: Double?
    var elapsed_secs: Double? // wall time spent in the current stage so far (live "elapsed" stopwatch)
    var waiting: String?      // download/upload: queued for the NAS transfer slot shared with
                              // Expurgate ("waiting for another app's NAS transfer to finish")
    // The step's LETTERED STAGES (engine/stagebar.py) — display only. The fields above stay
    // the whole step's numbers (the ETA, the header readout and the Dock read those).
    var stages: [String]?       // every stage, in order: lettered A, B, C
    var stage_idx: Int?         // the one running now (0-based)
    var stage_pct: Double?      // its own 0...100; nil = no honest number (label alone, no bar)
    var stage_notches: [Double]?  // its own segment boundaries, 0...1 of the stage
    var stage_seg_done: Int?    // ...and how many of those segments are finished
    var stage_sub: String?      // what it is doing right now ("attempt 2, under the peak cap")
    var stage_about: [String]?  // one sentence per stage on what it is — the bar's tooltips
}

struct HoldDTO: Codable {
    var code: String?           // "power"|"power-grace"|"disk"|"backlog"|"dv-gate"|"dual-remux"
                                // |"retry"|"nas"|"empty"|"done"|"parked"|"movie-wait"
    var secs: Int?              // power-grace: seconds until the run pauses
    var attempt: Int?           // retry: which attempt this is...
    var of: Int?                // ...out of how many before it counts as a real stall
    var fails: Int?             // parked: consecutive failures that gave up on the item
    var at: String?             // parked: the stage it kept failing at
}

struct OrchestratorDTO: Codable {
    var enabled: Bool?
    var running: Bool?
    var episode: String?
    var stage: String?          // STALE BY DESIGN: set at stage start, never cleared on completion,
                                // so it still names a stage during the 60 s retry after a failure.
                                // Use `stage_active` for liveness — never this.
    var stage_active: Bool?     // a heavy stage is EXECUTING right now. nil = an older engine; fall
                                // back to `progress != nil`, never to false (that would claim
                                // nothing is running mid-encode on a version skew).
    var hold: HoldDTO?          // set while the run thread is deliberately not executing a stage
    var message: String?
    var ended_reason: String?
    var progress: ProgressDTO?
    var current: UpNextDTO?     // the item ACTUALLY processing (so the header shows a YouTube video
                               // as channel+title, not the next TV episode inferred from up-next)
    var finishing: FinishingDTO?   // the item the FINISHER thread is draining (remux/upload/cleanup)
    var finishing2: FinishingDTO?  // the 2nd remux lane (backlog drain only — usually nil)
    var revising: FinishingDTO?    // an audio revision from Finished — deliberately lane-SHAPED so
                                   // the existing lane view renders it with no new code
    var plex_playing: Bool?        // a Plex client is streaming (the prefetcher stands down only
                                   // while the Plex throttle setting is on)
}

struct FinishingDTO: Codable {
    var ep: String?
    var stage: String?
    var pct: Double?
    var frames: Int?
    var total: Int?
    var elapsed_secs: Double?
    var eta_secs: Double?       // engine-computed, from THIS attempt's live rate (restart-safe)
    var notches: [Double]?      // remux: segment boundaries as 0..1 fractions (same bar as topaz)
    var seg_done: Int?          // remux: fully-encoded segment count (drives the flash + counter)
    var seg_total: Int?
    var holding: String?        // non-nil while this lane is preempted (another job has the machine)
    var fast: Bool?             // the 4K fast path (no Topaz) — a much shorter remux
    var repair_seg: Int?        // peak-repair pass (post-100%): 1-based segment being re-capped
    var repair_k: Int?          // ...which of the flagged segments this is (1-based)
    var repair_of: Int?         // ...how many segments were flagged over the cap
    var repair_done: Int?       // ...frames re-encoded so far within that segment
    var repair_total: Int?      // ...the segment's frame count (drives the cut-out's refill)
    // THE HELPER (2026-10-28): a helper-shared remux reports WHERE its segments stand — the Mac
    // fills from the front, the helper from the back. All nil without the helper.
    var segs_done: [Int]?       // 0-based indices of every finished segment (either machine)
    var helper_segs: [Int]?     // ...the ones the helper finished
    var mac_seg: [Double]?      // [index, frac 0...1] of the Mac's in-flight segment
    var helper_seg: [Double]?   // [index, frac 0...1] of the helper's in-flight segment
    var helper_fps: Double?     // the helper's live encode rate
    var step: String?           // fast remux (inject/ship): the labeled step running now —
                                // one bar at a time, pct = that step's own progress (nil =
                                // a label-only phase with no watchable output)
    // The step's LETTERED STAGES (engine/stagebar.py) — display only. The fields above stay
    // the whole step's numbers (the ETA, the header readout and the Dock read those).
    var stages: [String]?       // every stage, in order: lettered A, B, C
    var stage_idx: Int?         // the one running now (0-based)
    var stage_pct: Double?      // its own 0...100; nil = no honest number (label alone, no bar)
    var stage_notches: [Double]?  // its own segment boundaries, 0...1 of the stage
    var stage_seg_done: Int?    // ...and how many of those segments are finished
    var stage_sub: String?      // what it is doing right now ("attempt 2, under the peak cap")
    var stage_about: [String]?  // one sentence per stage on what it is — the bar's tooltips
    // Identity — `abandon_series` matches lanes on exactly these, and the puck labels with them.
    var series: String?
    var movie: Bool?
    var youtube: Bool?
    var source: String?
}

/// (season, episode) parsed from a display token ("S02E21" → (2, 21)) — NUMERIC, so E9
/// sorts before E10. nil for movies/YouTube, whose token is a title, not an ordinal.
enum EpisodeOrdinal {
    private static let sxxeyy = try! NSRegularExpression(pattern: #"S(\d+)E(\d+)"#,
                                                         options: [.caseInsensitive])
    static func parse(_ text: String?) -> (season: Int, episode: Int)? {
        guard let text, !text.isEmpty else { return nil }
        let r = NSRange(text.startIndex..., in: text)
        guard let m = sxxeyy.firstMatch(in: text, range: r),
              let sr = Range(m.range(at: 1), in: text), let er = Range(m.range(at: 2), in: text),
              let s = Int(text[sr]), let e = Int(text[er]) else { return nil }
        return (s, e)
    }
}

/// A helper-shared remux's segments, positioned (SteelBar draws them on the notch plan). nil
/// unless the engine reported segs_done.
struct SegLayout: Equatable {
    struct Live: Equatable { let index: Int; let frac: Double }
    let done: [Int]             // finished segments, 0-based, any machine
    let mac: Live?              // the Mac's in-flight segment
    let helper: Live?           // the helper's in-flight segment

    init?(done: [Int]?, mac: [Double]?, helper: [Double]?) {
        guard let done else { return nil }
        self.done = done
        self.mac = Self.live(mac)
        self.helper = Self.live(helper)
    }

    private static func live(_ v: [Double]?) -> Live? {
        guard let v, v.count >= 2, v[0].isFinite, v[1].isFinite, abs(v[0]) < 1e6 else { return nil }
        return Live(index: Int(v[0]), frac: min(1, max(0, v[1])))
    }

    /// Segment z spans notch z-1 ... notch z (the first starts at 0).
    static func span(_ z: Int, _ notches: [Double]) -> (lo: Double, hi: Double)? {
        guard z >= 0, z < notches.count else { return nil }
        return (z == 0 ? 0 : notches[z - 1], notches[z])
    }

    /// Every CONTIGUOUS run of finished segments as a (first, last) index pair, in order.
    static func runs(_ indices: [Int]) -> [(first: Int, last: Int)] {
        var out: [(first: Int, last: Int)] = []
        for i in Set(indices).sorted() {
            if let l = out.last, l.last + 1 == i { out[out.count - 1].last = i }
            else { out.append((i, i)) }
        }
        return out
    }

    /// A finished run with an identity that stays put while the bar fills: the run holding
    /// segment 0 is keyed by its first index, the run holding the LAST segment by its last
    /// index, any other by its first. A run appearing to the left of another (the Mac landing
    /// segment 0 after the helper landed the last one) then never takes over that run's view.
    struct Run: Identifiable, Equatable { let first: Int; let last: Int; let id: Int }

    static func keyedRuns(_ indices: [Int], count n: Int) -> [Run] {
        runs(indices).map { r in
            Run(first: r.first, last: r.last,
                id: r.first == 0 ? r.first : (r.last == n - 1 ? r.last : r.first))
        }
    }

    /// 1-based segment numbers with runs collapsed: [2, 9, 10] -> "3, 10–11".
    static func runsText(_ indices: [Int]) -> String {
        runs(indices).map { $0.first == $0.last ? "\($0.first + 1)"
                                                : "\($0.first + 1)\u{2013}\($0.last + 1)" }
            .joined(separator: ", ")
    }
}

extension FinishingDTO {
    var episodeOrdinal: (season: Int, episode: Int)? { EpisodeOrdinal.parse(ep) }
    var segLayout: SegLayout? { SegLayout(done: segs_done, mac: mac_seg, helper: helper_seg) }
    var stagePlan: StagePlan? {
        StagePlan(stages, stage_idx, stage_pct, stage_notches, stage_seg_done, stage_sub,
                  stage_about)
    }
}

extension ProgressDTO {
    var stagePlan: StagePlan? {
        StagePlan(stages, stage_idx, stage_pct, stage_notches, stage_seg_done, stage_sub,
                  stage_about)
    }
}

/// One step's lettered stages, as the engine published them (stagebar). nil unless the step
/// runs as a sequence of jobs — a step with one job has no stages and draws as it always did.
struct StagePlan: Equatable {
    let labels: [String]
    let idx: Int
    let pct: Double?            // the current stage's own 0...100 (nil = label alone)
    let notches: [Double]
    let segDone: Int
    let sub: String?

    let about: [String]         // what each stage is, a sentence each ("" when the engine has none)

    init?(_ stages: [String]?, _ idx: Int?, _ pct: Double?, _ notches: [Double]?,
          _ segDone: Int?, _ sub: String?, _ about: [String]? = nil) {
        guard let stages, let idx, stages.indices.contains(idx) else { return nil }
        labels = stages
        self.about = stages.indices.map { ($0 < (about?.count ?? 0)) ? about![$0] : "" }
        self.idx = idx
        self.pct = pct
        self.notches = notches ?? []
        self.segDone = segDone ?? 0
        self.sub = sub?.isEmpty == true ? nil : sub
    }

    /// "A", "B", … "Z", then "AA" — the stage's letter.
    static func letter(_ i: Int) -> String {
        let a = Int(UnicodeScalar("A").value)
        let head = i >= 26 ? letter(i / 26 - 1) : ""
        return head + String(UnicodeScalar(UInt8(a + i % 26)))
    }

    /// The label with its first letter capitalised ("copying the original video" → "Copying…").
    static func label(_ s: String) -> String { s.prefix(1).uppercased() + s.dropFirst() }

    var current: String { Self.label(labels[idx]) }
    /// "Stage B · Encoding the picture"
    var title: String { "Stage \(Self.letter(idx)) · \(current)" }
    /// The tooltip on stage `i`'s section of the bar: "Stage B · Encoding the picture", then
    /// what that stage is.
    func tip(_ i: Int) -> String {
        let head = "Stage \(Self.letter(i)) · \(Self.label(labels[i]))"
        return about[i].isEmpty ? head : head + "\n" + about[i]
    }
    /// The current stage's finished part: the bar's bright fill (its last finished segment).
    var completed: Double {
        let live = min(1, max(0, (pct ?? 0) / 100))
        if notches.isEmpty { return live }
        return segDone >= notches.count ? 1.0 : (segDone > 0 ? notches[segDone - 1] : 0)
    }
}

struct QueueNextDTO: Codable {
    var ep: String?
    var has_source: Bool?
    var has_dv: Bool?
    var source_name: String?
    var title: String?          // movies: clean display title (TV uses ep + source_name)
}

struct QueueDTO: Codable {
    var next: QueueNextDTO?
    var remaining_count: Int?
    var unwatched_count: Int?
    var done_count: Int?
    var source_count: Int?
    var featurette_count: Int?     // season-00 specials; >0 makes the featurettes toggle relevant
}

/// Per-show settings that apply to ANY show — active, or merely queued as a slot's
/// follow-up (all keyed by show name in show_profiles.json, so they persist before it runs).
struct ShowSettingsDTO: Codable {
    var preset: String?
    var configured: Bool?
    var unwatched_first: Bool?
    var do_featurettes: Bool?
    var has_featurettes: Bool?
    var normalize_audio: Bool?
    var replace_source: Bool?
    var output_mode: String?      // "auto" | "sdr" | "dv1000" (dv2000 retired 2026-10-18)
    var output_mode_effective: String?   // what it will ACTUALLY master as (auto already resolved)
    var extend_borders: Bool?     // AI border extension opt-in (rendered only on 4:3 shows)
    var extend_prompt: String?    // per-show wing prompt ("" = the built-in default)
    var extend_sets: Int?         // remembered set references (continuity book)
    var aspect: String?           // "4:3" | "16:9" | "other" | nil (not probed yet)
}

struct SeriesShowDTO: Codable, Identifiable {   // one active round-robin show (all rendered the same)
    var name: String?
    var preset: String?
    var configured: Bool?
    var unwatched_first: Bool?
    var do_featurettes: Bool?     // per-show: upscale the season-00 specials at all (they always run last)
    var normalize_audio: Bool?    // per-show loudness-boost gate (default on)
    var replace_source: Bool?     // per-show upload policy: master replaces the source (default on)
    var output_mode: String?      // what it OUTPUTS: auto | sdr | dv1000 (dv2000 retired)
    var output_mode_effective: String?   // auto already resolved against the source range
    var extend_borders: Bool?     // AI border extension (4:3 -> 16:9) opt-in, default off
    var extend_prompt: String?    // per-show wing prompt ("" = the built-in default)
    var extend_sets: Int?         // remembered set references (continuity book)
    var aspect: String?           // "4:3" | "16:9" | "other" | nil — drives the row's visibility
    var next_up: String?          // show queued to take this slot when this one finishes
    var next_up_armed: Bool?      // <10% left -> the follow-up is locked in + pre-downloading
    var near_done: Bool?          // >=90% done -> only then is "queue a follow-up" offered
    var next_up_profile: ShowSettingsDTO?   // the QUEUED show's own settings (configurable early)
    var queue: QueueDTO?
    var id: String { name ?? "" }
}

struct SeriesStateDTO: Codable {
    var selected: String?            // the PRIMARY series (active[0])
    var active: [String]?            // the round-robin set (1-3 nas dirs, ordered)
    var rotation: Int?               // index into active of whose turn is next
    var queue: QueueDTO?             // the primary's queue (back-compat)
    var shows: [SeriesShowDTO]?      // ALL active shows, in order — each rendered as the same block
    var titles: [String: String]?    // nas_dir -> Plex display title
    var borders_ready: Bool?         // Comfy + all extend models installed (row visibility)
}

struct MovieItemDTO: Codable, Identifiable {
    var name: String?      // basename (queue + preset id)
    var dir: String?       // the movie's FTP folder
    var title: String?     // clean display title
    var watched: Bool?
    var preset: String?    // the Topaz preset chosen for this queued movie
    var normalize_audio: Bool?   // per-movie loudness-boost gate (keyed by title, like preset)
    var replace_source: Bool?    // per-movie upload policy (keyed by title, like preset)
    var output_mode: String?     // per-movie output range (keyed by title, like preset)
    var output_mode_effective: String?  // auto already resolved against the source range
    var bytes: Int?        // the file's size on the NAS (0/nil = the listing didn't say)
    var tags: [String]?    // filename-parsed routing tags: 4K/1080p, HDR/DV, codec, REMUX
    var route: String?     // approximate route + duration hint ("fast path ~2.5× runtime")
    var has_dv: Bool?      // already Dolby Vision — badged, combine-only (no plain add)
    var companion: Bool?   // a seedbox counterpart is KNOWN to exist, so the best-of combine is
                           // worth offering on this row whatever its resolution
    var combine: Bool?     // queued as a COMPANION COMBINE (best-of merge with a seedbox copy)
    var dv_profile: Int?   // 7 = a KNOWN Dolby Vision profile 7 movie: the DV 7 filter queues it
                           // to become 8.1 in place (engine/dvlane.py); nil = not known to be 7
    var dv_el: String?     // its enhancement layer: "MEL" / "FEL" / "dual" (nil when unknown)
    var id: String { name ?? title ?? "" }

    /// "18.9 GB" — empty when the listing carried no size, so an unknown reads as absent
    /// rather than as "0 GB", which would look like a broken file.
    var sizeLabel: String {
        guard let b = bytes, b > 0 else { return "" }
        let gb = Double(b) / 1e9
        return gb >= 100 ? String(format: "%.0f GB", gb) : String(format: "%.1f GB", gb)
    }

    // "4K · HDR · HEVC · 18.9 GB — fast path ~2.5× runtime" (empty when the name carries
    // no tags and the listing gave no size)
    var pipelineHint: String {
        let t = ([tags ?? [], [sizeLabel]].flatMap { $0 }).filter { !$0.isEmpty }
            .joined(separator: " · ")
        let parts = [t, route ?? ""].filter { !$0.isEmpty }
        return parts.joined(separator: " — ")
    }
}

// THE DOLBY VISION PROFILE 7 -> 8.1 LANE (engine/dvlane.py via the state poll's `dv_convert`).
// A queued P7 movie is copied down, its RPU rewritten (no re-encode), and swapped back over the
// original under the same name — beside the TV pipeline, not in its queue.
struct DVLaneStepDTO: Codable {          // what one of the lane's two threads is doing now
    var name: String?
    var title: String?
    var phase: String?       // checking | download | convert | upload | swap
    var done: Int?           // bytes moved (download/upload) or percent (convert)
    var total: Int?
    var note: String?        // e.g. "waiting: this movie is playing on Plex"
    var throttled: Bool?     // transfers are capped: someone has a Plex session open, or Plex is busy
    var throttle_why: String?  // "watching" | "plex-busy"
    var rate: Int?           // bytes per second over this step so far
}

struct DVSummaryDTO: Codable {
    var total: Int?
    var by_state: [String: Int]?   // pending / active / done / failed -> count
    var saved_bytes: Int?          // NAS space freed by finished conversions
    var bytes_left: Int?           // size of what is still to convert
}

struct DVQueueEntryDTO: Codable, Identifiable {
    var name: String?        // the REAL filename (the book's key)
    var title: String?
    var bytes: Int?
    var state: String?       // pending | active | done | failed
    var phase: String?       // download | convert | converted | upload | swap (active only)
    var el: String?
    var error: String?
    var size_out: Int?
    var plex_pending: Bool?  // replaced; Plex is told once nobody is streaming
    var tries: Int?          // failed attempts so far (a movie with a verified new file gets 5)
    var retry_at: Double?    // epoch seconds: waiting out its pause before the next attempt
    var row: String?         // the library row's name (FTP wire form) this entry came from
    var id: String { name ?? row ?? "" }
}

struct DVLinkDTO: Codable {             // the Mac's link to the NAS for the lane's transfers
    var iface: String?       // "en12"
    var bound: Bool?         // the transfers are pinned to `iface` (the setting's choice)
    var wired: Bool?         // ...and it is an Ethernet link
    var priority: String?    // the NAS network setting this was chosen under
    var unavailable: Bool?   // Ethernet only, and no cable: the lane waits
    var age: Int?            // seconds since the lane last looked — shown only while fresh
    var kind: String?        // "Ethernet" / "Wi-Fi" / ...
    var name: String?        // the network service's name ("Living Room 5G LAN")
    var speed: String?       // "2.5 GbE"
    var ip: String?
    var via: String?         // how the last connection reached the NAS: "lan" | "tailscale"
}

struct DVConvertDTO: Codable {
    var running: Bool?
    var link: DVLinkDTO?     // nil until the lane has opened a connection
    var note: String?        // why the lane is idle: waiting for disk / for the NAS
    var ship_tries: Int?     // attempts a movie gets before its files are deleted from this Mac
    var fetch: DVLaneStepDTO?
    var ship: DVLaneStepDTO?
    var summary: DVSummaryDTO?
    var queue: [DVQueueEntryDTO]?
    var error: String?
}

struct MovieSelectedDTO: Codable {        // the curated queue
    var items: [MovieItemDTO]?
    var next: QueueNextDTO?
    var count: Int?
}

struct MoviesStateDTO: Codable {
    var selected: MovieSelectedDTO?       // what's queued to process
    var library: [MovieItemDTO]?          // the searchable pool (ALL movies; has_dv badged)
    var reachable: Bool?
    var titles: [String: String]?         // file basename -> Plex movie title
    var companions: [String: CompanionDTO]?   // basename -> pairing/verdict state (book_view)
}

struct CompanionCandidateDTO: Codable, Identifiable {
    var name: String?
    var path: String?      // relay virtual path (/seedbox/…)
    var size: Int64?
    var is_dir: Bool?
    var id: String { path ?? name ?? "" }
}

struct VerdictReencodeDTO: Codable {
    var predicted: Bool?
    var basis: String?     // "measured" | "estimate"
    var mbps: Double?
}

struct VerdictDTO: Codable {
    var video_from: String?    // "nas" | "remote"
    var video_why: String?
    var rpu_from: String?      // "nas" | "remote" | "native"
    var rpu_profile: String?   // "8.1" / "7.x" / "native"
    var rpu_inline: Bool?
    var rpu_why: String?
    var audio_from: String?
    var audio_why: String?
    var subs_from: String?
    var reencode: VerdictReencodeDTO?
    var cut_warning: String?   // runtimes differ — likely different cuts
    var specs: [String: String]?   // side -> one-line spec for the card
}

struct CompanionDTO: Codable {
    var status: String?        // searching|found|paired|probing|ready|confirmed|error|vanished|mismatch
    var title: String?
    var candidates: [CompanionCandidateDTO]?
    var companion: CompanionCandidateDTO?
    var verdict: VerdictDTO?
    var error: String?
}

struct YouTubeChannelDTO: Codable, Identifiable {   // a queued channel (standing subscription)
    var channelId: String?
    var title: String?
    var folder_name: String?
    var scope: String?        // "popular" | "all"
    var capped: Bool?         // per-channel length limit (≤ max_youtube_minutes) on/off
    var paused: Bool?         // paused → no downloading/upscaling, but keeps existing files
    var max_age_days: Int?    // delete/skip videos older than this many days (0 = no limit)
    var preset: String?       // per-channel Topaz preset (keyed by folder)
    var normalize_audio: Bool?   // per-channel loudness-boost gate (keyed by folder, like preset)
    var output_mode: String?  // per-channel output range (keyed by folder, like preset)
    var output_mode_effective: String?   // auto already resolved (youtarr sources are SDR)
    var pending: Int?         // videos to upscale (within cap + scope, not done)
    var downloaded: Int?      // videos youtarr has on disk
    var via_link: Bool?       // added by PASTING A LINK and not one of your real subscriptions —
                              // behaves identically, but badged so the list doesn't imply you follow it
    var warmup: Int?          // a NEW channel: first videos still owed by its warm-up (0/absent = ordinary)
    var id: String { channelId ?? title ?? "" }
}

struct YTImportDTO: Codable, Identifiable {   // one batch imported from a pasted link
    var id: String?
    var kind: String?          // "playlist" | "video"
    var title: String?         // the playlist's name ("" for a single video)
    var source_url: String?
    var count: Int?            // how many videos this import queued
    var total: Int?            // the playlist's true length (> count if it was capped)
    var remaining: Int?        // how many are still to upscale
    var added_at: Int?
    // A batch is as configurable as a queued channel (user-asked 2026-08-28): its settings
    // live under settings_key ("import:<id>") in the ordinary show-profiles store.
    var settings_key: String?
    var paused: Bool?
    var normalize_audio: Bool?
    var output_mode: String?
    var output_mode_effective: String?
}

struct YTLinkResolveDTO: Codable {            // action: resolve_link — NO side effects
    var status: String?        // ok | bad-url | playlist-unreadable | channel-unresolved
    var kind: String?          // video | playlist | channel | unknown
    var ambiguous: Bool?       // watch?v=…&list=… — the user picks which they meant
    var video_id: String?
    var playlist_id: String?
    var channel_id: String?
    var title: String?
    var channel_title: String?
    var count: Int?
    var subscribed: Bool?      // a channel link that IS one of your subscriptions
}

struct YTImportResultDTO: Codable {           // action: import_link
    var status: String?        // queued | already-queued | bad-url | youtarr-unreachable | channel-queued | empty | short
    var shorts: Int?           // empty: how many of the playlist's videos were Shorts (never imported)
    var batch: String?
    var kind: String?
    var title: String?
    var count: Int?
    var total: Int?
    var truncated: Bool?
    var subscribed: Bool?
}

struct HistoryItemDTO: Codable, Identifiable {   // one finished master (/api/history)
    var nas_path: String?
    var kind: String?          // episode | movie | youtube
    var title: String?
    var series: String?
    var ep: String?
    var gain: Double?          // the loudness boost that was applied, if any
    var audio: String?         // probed codec — lossless is never re-encoded
    var note: String?
    var at: Int?
    var revised: Int?
    var revising: Bool?
    var can_revise: Bool?
    var why: String?           // why not, when it can't
    var id: String { nas_path ?? title ?? "" }
}

struct HistoryDTO: Codable {
    var items: [HistoryItemDTO]?
}

struct YTImportEnvelopeDTO: Codable {   // import_link replies with the refreshed queue + this
    var `import`: YTImportResultDTO?
}

struct YouTubeStateDTO: Codable {
    var items: [YouTubeChannelDTO]?       // the queued channels (unlimited)
    var count: Int?
    var connected: Bool?                  // is the YouTube account connected (OAuth)?
    var imports: [YTImportDTO]?           // batches added by pasting a link (the "Imported" group)
}

struct YTSubscriptionDTO: Codable, Identifiable {   // one of the user's real subscriptions
    var channelId: String?
    var title: String?
    var id: String { channelId ?? title ?? "" }
}

struct ChannelsResponseDTO: Codable {     // /api/channels
    var channels: [YTSubscriptionDTO]?
    var connected: Bool?
    var configured: Bool?                  // Google OAuth client (id+secret) present in config?
}

struct YTConnectDTO: Codable {            // /api/youtube-connect
    var connected: Bool?
    var configured: Bool?                  // Google OAuth client present? (false → Connect can't do anything)
    var auth_url: String?
    var subscriptions: Int?
}

struct SettingsDTO: Codable {
    var activated: Bool?        // appliance mode: persisted arm state (survives stops/relaunches)
    var poll_minutes: Int?
    var dim_after_minutes: Int?           // idle this long → backlight 0 (0 = Off); no auto-restore
    var max_peak_mbps: Int?               // hard 1-second peak-bitrate ceiling on every shipped master
    var audio_target_lufs: Int?           // smart loudness boost target (measured per item; 0 = off)
    var max_youtube_minutes: Int?
    var youtube_every_tv_episodes: Int?   // serve 1 YouTube video per this many TV episodes
    var youtube_videos_per_burst: Int?    // ...or this many videos back-to-back per firing
    var min_adapter_watts: Int?           // power sufficiency = a brick of at least this wattage
    var plex_throttle: Bool?              // ease off the NAS while anyone has Plex open (default on)
    var nas_network: String?              // which link big NAS transfers take: "ethernet" (first,
                                          // the default) / "wifi" (first) / "ethernet_only"
    var helper_enabled: Bool?             // a Linux machine on Ethernet shares the remux (default off)
    var helper_remote: Bool?              // ...and over its VPN (Tailscale) when it's away (default off)
    var helper_host: String?              // its name or IPv4 address ("" = not set up)
    var helper_user: String?              // its ssh login ("" = not set up)
    var helper_key: String?               // the ssh key the Mac signs in with, as saved ("~/...")

    // Scheduling / capacity — universal, and none of them change how a file is encoded.
    var max_active_shows: Int?            // how many shows share the round-robin
    var finisher_lanes: Int?              // max concurrent remuxes (1 = a quieter machine)
    var min_free_gb: Int?                 // disk floor that must stay free before an item may start
    var prefetch_cap_gb: Int?             // download-ahead buffer ceiling (0 = off)
    var max_episode_fails: Int?           // failures of one episode before it's parked
    var unplug_grace_seconds: Int?        // power-blip tolerance mid-stage
    var seg_eta_after_minutes: Int?       // show the current segment's ETA while THAT segment has
                                          // more than this left (a readout threshold, not behaviour)
    // NOTE: max_peak_mbps + audio_target_lufs stay in the DTO (the state poll carries them) but
    // deliberately have NO control — they dictate the output bytes. Everything above decides
    // only what runs, when, and what qualifies.
}

extension SettingsDTO {
    /// Read one Int setting by its engine key, so the Settings popup can render every numeric
    /// knob with ONE row component instead of a bespoke Binding per field. Keys are exactly the
    /// ones in engine/settings.py DEFAULT_SETTINGS — an unknown key reads nil and the row falls
    /// back to its own default, so a typo degrades to "shows the default" rather than crashing.
    subscript(int key: String) -> Int? {
        switch key {
        case "poll_minutes":              return poll_minutes
        case "dim_after_minutes":         return dim_after_minutes
        case "max_peak_mbps":             return max_peak_mbps
        case "audio_target_lufs":         return audio_target_lufs
        case "max_youtube_minutes":       return max_youtube_minutes
        case "youtube_every_tv_episodes": return youtube_every_tv_episodes
        case "youtube_videos_per_burst": return youtube_videos_per_burst
        case "min_adapter_watts":         return min_adapter_watts
        case "max_active_shows":          return max_active_shows
        case "finisher_lanes":            return finisher_lanes
        case "min_free_gb":               return min_free_gb
        case "prefetch_cap_gb":           return prefetch_cap_gb
        case "max_episode_fails":         return max_episode_fails
        case "unplug_grace_seconds":      return unplug_grace_seconds
        case "seg_eta_after_minutes":     return seg_eta_after_minutes
        default:                          return nil
        }
    }

    /// The helper is set up once its address and login are saved (the engine's "not set up" is
    /// either one empty). Until then Settings shows no Helper switch and Setup no check rows.
    /// After it, Setup shows every row the engine sends, even when a saved field can't be used:
    /// the engine's own `configured` is false then, and its sign-in row says which field.
    var helperConfigured: Bool { !(helper_host ?? "").isEmpty && !(helper_user ?? "").isEmpty }
}

struct PresetDTO: Codable, Identifiable {
    var key: String
    var label: String
    var desc: String
    var id: String { key }
}

struct ShowProfileDTO: Codable {
    var show: String?
    var configured: Bool?
    var preset: String?
    var unwatched_first: Bool?
    var normalize_audio: Bool?
    var replace_source: Bool?
    var output_mode: String?
    var output_mode_effective: String?
    var extend_borders: Bool?
    var extend_prompt: String?
    var extend_sets: Int?
    var aspect: String?
    var catalog: [PresetDTO]?
}

/// GET /api/borders/status — the border-extender environment for the Setup group.
struct BordersEnvDTO: Codable {
    var ok: Bool?
    var install_dir: String?
    var checkout: String?
    var models_dir: String?
    var desktop_version: String?
    var comfy_version: String?
    var vhs: Bool?                // ComfyUI-VideoHelperSuite present (NOT bundled with the app)
    var port: Int?
    var missing: [String]?
}

struct BordersModelDTO: Codable {
    var label: String?
    var rel: String?
    var present: Bool?
    var bytes: Int64?
    var expected: Int64?
    var state: String?            // "ok" | "truncated" (resumes in place) | "missing"
}

struct BordersStatusDTO: Codable {
    var env: BordersEnvDTO?
    var models: [String: BordersModelDTO]?
    var ready: Bool?
    var missing: [String]?
    var sec_per_chunk: Double?    // learned median — projects hours/episode
    var chunk_frames: Int?
}

/// GET/POST /api/media-libraries — which NAS folders are TV / Movies / YouTube.
struct MediaLocationDTO: Codable {
    var container: String?     // Plex's own (container) path
    var ftp: String?           // mapped NAS FTP path, nil when unmappable
    var exists: Bool?          // verified by listing it over FTP
}

struct MediaLibraryDTO: Codable, Identifiable {
    var key: String?           // Plex section key
    var title: String?
    var plex_type: String?     // show | movie | artist | photo
    var routable: Bool?        // show/movie — the only types this pipeline can process
    var default_kind: String?  // tv | movie | youtube | youtube_staging | nil
    var locations: [MediaLocationDTO]?
    var id: String { key ?? title ?? "" }
}

struct MediaAssignmentDTO: Codable {
    var roots: [String]?
    var source: String?        // plex | override | default
}

struct MediaLibrariesDTO: Codable {
    var error: String?
    var detail: String?
    var libraries: [MediaLibraryDTO]?
    var overrides: [String: String]?
    var proposed: [String: MediaAssignmentDTO]?
    var in_force: [String: [String]]?
    var matches_in_force: Bool?
    var restart_required: Bool?
    var kinds: [String]?
}

/// GET/POST /api/youtarr-config — youtarr's own settings, which Visionary depends on.
struct YoutarrRowDTO: Codable, Identifiable {
    var key: String?
    var current: String?      // stringified by the server-side encoder below
    var desired: String?      // what Setup will set it to ("" = nothing to change)
    var ok: Bool?
    var why: String?
    var id: String { key ?? "" }
}

struct YoutarrConfigDTO: Codable {
    var error: String?
    var detail: String?
    var ok: Bool?
    var rows: [YoutarrRowDTO]?
    var output_dir: String?
}

struct YoutarrApplyDTO: Codable {
    var ok: Bool?
    var error: String?
    var status: YoutarrConfigDTO?
}

struct DetectPresetDTO: Codable {   // /api/detect-preset → an auto-detected key, or nil = ask
    var preset: String?
}

struct ScratchItemDTO: Codable, Identifiable {   // one entry currently in the topaz-scratch folder
    var name: String?
    var bytes: Int?
    var is_dir: Bool?
    var id: String { name ?? "" }
}

struct WindowDTO: Codable {
    var start: String?
    var end: String?
    var in_window: Bool?
}


struct UpNextDTO: Codable, Identifiable {
    var kind: String?          // "movie" | "episode" | "youtube"
    var ep: String?            // episodes (→ defer key)
    var source_name: String?   // episodes (→ title)
    var series: String?        // episodes: which show (round-robin) — nas dir
    var title: String?         // movies + youtube videos
    var name: String?          // movies + youtube (basename → remove/reorder key)
    var channel: String?       // youtube: which channel
    var priority: Bool?        // youtube: "run now" pressed — jumps the queue at the next boundary
    // skipped this run for lack of room: the free space it needs, and how much more the disk
    // must free for it (0: there is room now — the next pick takes it again). nil: not skipped
    var room_need_gb: Int?
    var room_gb: Int?
    // sent, but youtarr is still fetching it — it holds its place in the queue and says so
    // rather than claiming it runs next (a 4K fetch is minutes, and hiding it read as "the
    // send did nothing")
    var awaiting_download: Bool?
    // priority = wears the "running next" mark: a video the user activated (jumps=true —
    // a send / run-now, preempts at the next safe boundary) or an individually imported one
    // (jumps=false — asked for by hand, but rides the ordinary cadence)
    var jumps: Bool?
    var id: String { [kind, series, channel, ep, title, source_name, name].compactMap { $0 }.joined(separator: "|") }
}

/// The helper's one-line status (engine helper.status_summary(); /api/state "helper").
struct HelperDTO: Codable {
    var enabled: Bool?
    var state: String?          // "connected" | "ready" | "paused" | "off" | "not_connected"
    var detail: String?         // the text after the dot ("waiting for the next segment")
    var host: String?           // the machine's own name — tooltip only, never on the line
    var tooltip: String?        // "hostname · IPv4 over Ethernet"
}

struct StateDTO: Codable {
    var automation_enabled: Bool?
    var status: String?
    var power: PowerDTO?
    var scratch: ScratchDTO?
    var window: WindowDTO?
    var generated_at: String?
    var scratch_contents: [ScratchItemDTO]?   // plain preview of the topaz-scratch folder
    var mode: String?                  // "tv" | "movie" | "youtube" — the nav bar VIEW
    var up_next: [UpNextDTO]?          // next ~10 items to process (movies + youtube jump ahead of episodes)
    var series: SeriesStateDTO?
    var movies: MoviesStateDTO?
    var dv_convert: DVConvertDTO?      // the DV profile 7 -> 8.1 lane (engine/dvlane.py)
    var youtube: YouTubeStateDTO?
    var orchestrator: OrchestratorDTO?
    var settings: SettingsDTO?
    var helper: HelperDTO?             // the helper's status line (absent on an older engine)
    var show_profile: ShowProfileDTO?
    var log: [String]?          // Recent failures. Surfaced ONLY inside Settings > Advanced --
                                // never on the main page, where it was an unwanted banner.
}

struct SeriesListDTO: Codable {
    var series: [String]?
    var selected: String?
    var queue: QueueDTO?
    var reachable: Bool?
}

struct SelftestDTO: Codable {
    var ok: Bool?
    // exact-version gate (engine/preflight.py; see engine/versions.py) — all optional so an
    // older engine's selftest payload still decodes.
    var topaz_version_ok: Bool?
    var hard_ok: Bool?                 // false → the server refuses to arm (409)
    var found: [String: String]?       // failing check id -> human detail ("found X; require Y")
    var setup_complete: Bool?          // ALL preflight checks pass → the Setup section
                                       // auto-collapses and the "Finish setup" card hides
}

// ---- in-app Setup (onboarding) ------------------------------------------------------

struct PreflightCheckDTO: Codable, Identifiable {
    var id: String?                    // check id ("brew_tools", "topaz_version", ...)
    var ok: Bool?
    var severity: String?              // "fail" | "warn" | "optional" (shown, never counted)
    var detail: String?
    var fix: String?                   // remediation text/command — ALWAYS present now
}

struct PreflightDTO: Codable {
    var ok: Bool?
    var hard_ok: Bool?
    var setup_complete: Bool?
    var brew_present: Bool?            // false → dependency installs are copy-only
    var checks: [PreflightCheckDTO]?
    subscript(check id: String) -> PreflightCheckDTO? {
        checks?.first { $0.id == id }
    }
}

struct ConfigDTO: Codable {
    var fields: [String: String]?      // non-secret values verbatim (secrets always "")
    var secrets_set: [String: Bool]?   // secret keys → stored-or-not (values never sent)
    var path: String?
}

struct ConfigTestDTO: Codable, Equatable {
    var ok: Bool?
    var detail: String?
    var url: String?      // discovery: the found service base URL (autofills its field)
    var authed: Bool?     // relay only: the Shuttle token verified — fully connected
}

struct AutoConnectDTO: Codable, Equatable {           // one sweep: plex / youtarr / relay
    var ok: Bool?
    var detail: String?                     // "configure the NAS first" when unconfigured
    var found: [String: ConfigTestDTO]?
}

struct InstallJobDTO: Codable {
    var what: String?
    var state: String?                 // "running" | "ok" | "failed"
    var rc: Int?
    var tail: [String]?                // live output (bounded ring server-side)
}

struct InstallStatusDTO: Codable {
    var active: String?
    var jobs: [String: InstallJobDTO]?
}

struct DvProbeDTO: Codable {
    var ok: Bool?
    var detail: String?
    var uploaded_to: String?
    var cron: String?
}

/// GET /api/helper/setup — the helper's setup checks (engine helper.setup_status). All optional,
/// so an engine without them (or with a field more) still decodes.
struct HelperCheckDTO: Codable {
    var id: String?                    // "login" | "wired" | "worker" | "x265" | "sleep" | "helper"
    var ok: Bool?                      // nil = not checked yet / not applicable (sleep: never false)
    var detail: String?                // plain words for the row
    var action: String?                // "" | "authorize" | "helper_worker" | "helper_x265"
}

struct HelperSetupDTO: Codable {
    var configured: Bool?              // set up and every field usable (false: the login row says why)
    var host: String?
    var user: String?
    var key: String?                   // as saved, unexpanded
    var key_exists: Bool?              // false → "Create key"
    var pubkey: String?                // absolute path of <key>.pub, "" when missing
    var authorize_cmd: String?         // "ssh-copy-id -i <key>.pub user@host", "" when not set up
    var mac_x265: String?              // this Mac's x265 version token, "" when none
    var helper_x265: String?           // the helper's, "" when unknown
    var checks: [HelperCheckDTO]?      // in that order: login, wired, worker, x265, sleep, helper
                                       // (an older engine has no sleep)
    var checked_at: Double?            // epoch, 0 = never
    subscript(check id: String) -> HelperCheckDTO? {
        checks?.first { $0.id == id }
    }
}

/// What Setup's Helper group shows, decided here with no SwiftUI so engine/test_helper_setup_rows.py
/// can compile and run it (the MovieRoutes pattern). SetupViews only draws it.
extension HelperSetupDTO {
    static let rowOrder = ["login", "wired", "worker", "x265", "sleep", "helper"]
    static let rowTitles = ["login": "Signs in", "wired": "Ethernet", "worker": "Worker",
                            "x265": "x265", "sleep": "Sleep", "helper": "Status"]
    /// The settings whose save checks the helper again, fresh: what it signs in with, and the
    /// Helper switch (its Status row and the Ready line follow it).
    static let recheckKeys: Set<String> = ["helper_host", "helper_user", "helper_key", "helper_enabled",
                                           "helper_remote"]

    /// The rows, once the app has an address and login saved. An answer the engine calls not set
    /// up still shows: its sign-in row says which saved field can't be used (or why the check
    /// failed), and all its rows are nil, so it is never Ready.
    static func rows(_ h: HelperSetupDTO?, appConfigured: Bool) -> [HelperCheckDTO] {
        appConfigured ? rowOrder.compactMap { h?[check: $0] } : []
    }

    /// A row's dot. Switched off, the status is just that, not a fault: neutral until it is on.
    static func dot(_ c: HelperCheckDTO, switchedOn: Bool) -> Bool? {
        c.id == "helper" && !switchedOn ? (c.ok == true ? true : nil) : c.ok
    }

    /// Every check passes. Two exceptions: switched off, the status ("off" is then a choice, not
    /// something left to set up), and sleep, which only ever informs (nil: grey, never a fault).
    static func ready(_ checks: [HelperCheckDTO], switchedOn: Bool) -> Bool {
        !checks.isEmpty && checks.allSatisfy {
            $0.ok == true || ($0.id == "sleep" && $0.ok == nil) || ($0.id == "helper" && !switchedOn)
        }
    }

    /// A row's job button waits while another job runs, and while a check runs: the row may still
    /// show the verdict from before the job that just finished.
    static func jobButtonDisabled(active: String?, runningThis: Bool, checking: Bool) -> Bool {
        (active != nil && !runningThis) || checking
    }
}

struct ApiErrorDTO: Codable {          // 4xx bodies (the arm-gate 409 carries `checks`)
    var error: String?
    var detail: String?
    var hint: String?
    var checks: [PreflightCheckDTO]?
}
