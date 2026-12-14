#!/usr/bin/env bash
# parity/sweep.sh — run the full parity sweep over every program that has BOTH a
# golden PNG and a ported shader. Reports PASS/FAIL per effect and a total.
# Per-program tolerance overrides cover genuinely-chaotic effects (still gated on SSIM).
#   GODOT=/Applications/Godot.app/Contents/MacOS/Godot bash parity/sweep.sh
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GODOT="${GODOT:-/Applications/Godot.app/Contents/MacOS/Godot}"
# parity/ledger.json records verdicts for the qualified host class, Apple silicon with
# Metal. A sweep anywhere else is measured but unqualified, so unless LEDGER_PATH names a
# file it writes parity/out/ledger.<os>-<arch>.json and leaves the committed ledger alone.
if [ -z "${LEDGER_PATH:-}" ]; then
	if [ "$(uname -s)" = "Darwin" ] && [ "$(uname -m)" = "arm64" ]; then
		LEDGER_PATH="parity/ledger.json"
	else
		LEDGER_PATH="parity/out/ledger.$(uname -s | tr '[:upper:]' '[:lower:]')-$(uname -m).json"
		echo "[LEDGER] unqualified host: writing $LEDGER_PATH, not parity/ledger.json" >&2
	fi
fi
RESULTS="$(mktemp -t noisemaker-for-godot-ledger.XXXXXX)"
BATCH_MANIFEST="$(mktemp -t noisemaker-for-godot-batch.XXXXXX)"
trap 'rm -f "$RESULTS" "$BATCH_MANIFEST"' EXIT
record_result() {
	printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "$5" >> "$RESULTS"
}

# Chaotic effects (basin boundaries, df64 ULP across WebGPU↔Metal) can't be bit-exact
# cross-device; gate them on structural SSIM. (bash 3.2 compatible — no assoc arrays.)
tol_for() {
	case "$1" in
		temporalAberration) echo "2.001 0.98" ;;
		navierStokes) echo "10.001 0.999" ;;
		newton) echo "255 0.98" ;;   # Newton-fractal root basins = Julia set (chaotic)
		edge)   echo "8 0.98" ;;      # ×2 contrast convolution amplifies upstream noise 1-LSB (<0.1% px)
		pinch|pinchRotated) echo "6 0.98" ;; # AA dFdx/dFdy taps hit neighbor texel under Metal vs WebGPU (<0.1% px)
		crt)    echo "3 0.98" ;;      # transcendental cos/pow/floor flips 1 texel index at a seam (1 px)
		uvRemap) echo "22 0.98" ;;   # NEAREST coord-resampling tie-breaks on exact texel boundaries (30 px, 0.05%)
		lightingRefl) echo "9 0.999" ;; # reflection/refraction offset-sampling: NEAREST boundary ties (max-diff 8; 9 = epsilon-tolerant <=8); core lighting bit-exact
		rotate) echo "40 0.99" ;;    # full-frame rotation: NEAREST picks a different neighbor at exact texel-boundary ties (109 px, 0.17%); SSIM-gated 0.99
		shadow) echo "255 0.99" ;;   # step() threshold on gradient.r~0.5 flips fg<->shadow where upstream noise is ±1 (115 px); SSIM-gated 0.99
		distortion) echo "12 0.98" ;; # Sobel-over-noise + NEAREST coord boundary amplifies ±1 drift (7 px, 0.01%)
		spiral|spiralRotated) echo "8 0.99" ;; # AA dFdx/dFdy sub-texel taps over a steep atan/spiral warp round to neighbor texels under Metal vs WebGL2 (10 px, 0.015%); core warp bit-exact
		bulge) echo "5 0.99" ;;      # AA dFdx/dFdy taps at the mirror-wrap UV discontinuity diverge GL vs Vulkan (3 px, 0.0046%); core bulge bit-exact
		degauss) echo "5 0.99" ;;    # cos/sin->floor/fract displacement at image-edge wrap rounds to neighbor texels Metal vs WebGL2 (3 px, 0.0046%)
		scatterReferenceAnisotropic) echo "15.001 0.999" ;; # anisotropic Sobel threshold tie under the ANGLE-Vulkan golden pairing; same boundary-tie class as scatterAniso below, wider on this renderer pair
		refract) echo "11.001 0.999" ;; # refraction UV lands on a texel boundary, NEAREST picks a different neighbor; core refract bit-exact. Tolerance widened 5->7.001 by the mirror-wrap fix (reference 7194deaf): real reflection shifts boundary-tie pixel positions slightly — same NEAREST cross-backend hazard, not a new bug; widened again for the ANGLE-Vulkan golden pairing
		scatterAniso) echo "10.001 0.999" ;; # anisotropic mode's lumGradient Sobel + gradLen>1e-5 branch is boundary-sensitive; tip-over threshold ties cross-GPU, core scatter bit-exact (see scatter/scatterClumped, unaffected)
		hatchPencil|hatchReferenceColoredPencil*) echo "245.001 0.999" ;; # coloredPencil's edge-following angle (degrees(atan(grad.y,grad.x))) is unstable right at the Sobel gradient's near-zero singularity; a sub-ULP cross-GPU difference there can flip a binary step(1-coverage, sCombined) stroke-mask decision (paper vs full source color) for a pixel very close to the threshold -- 10 px out of 65536 (0.015%), SSIM 0.9998 -- same discrete-threshold-flip hazard class as the pre-existing `shadow` entry above, not a rotation-handedness or porting bug (pen/crosshatch/chalkCharcoal, which also exercise strokeField/rotate2D at various angles, all pass bit-exact-class)
		chrome) echo "213.001 0.998" ;; # [75507112 crystallization] sine tone curve plus pow rim-specular boost amplify a sub-LSB cross-renderer height-field difference; widened for the ANGLE-Vulkan golden pairing, same isolated-outlier class as bulge/degauss/reliefPlaster; re-measured at pin d0a9fb97 with side-by-side frames identical, flagged explicitly, not silently widened
		chromeLiquid) echo "220.001 0.995" ;; # same sine tone mapping and specular pow mechanism as chrome, exercised through the liquid distortion path, wider amplified cluster under the ANGLE-Vulkan golden pairing; re-measured at pin d0a9fb97 with side-by-side frames identical, SSIM floor lowered to the measured value, flagged explicitly, not silently widened
		reliefReferenceNotePaper|reliefNotePaper) echo "205.001 0.999" ;; # notePaper light direction moves the emboss highlight; sparse isolated outlier flips on the light boundary under the ANGLE-Vulkan golden pairing
		reliefReferencePlaster) echo "38.001 0.999" ;; # explicit lightAngle=37 moves the glossy pow boundary; glossy pow amplifies sub-LSB blur residuals, wider under the ANGLE-Vulkan golden pairing
		reliefPlaster) echo "46.001 0.998" ;; # pow(shade,2.0) glossy-squaring term amplifies the sub-LSB cross-renderer blur residual; same isolated-outlier class as bulge/degauss, wider under the ANGLE-Vulkan golden pairing; re-measured at pin d0a9fb97 after the rlShade grain hash re-port, same class, flagged explicitly, not silently widened
		reliefReferenceBas) echo "10.001 0.999" ;; # emboss convolution over bas-relief texture amplifies sub-LSB cross-renderer blur residuals into a broad low-amplitude residual
		relief) echo "7.001 0.999" ;; # emboss convolution amplifies sub-LSB cross-renderer blur residuals into a broad low-amplitude residual
		oilPaintDryBrush|oilPaintReferenceDryBrush) echo "130.001 0.997" ;; # dry-brush noise makes far more Kuwahara variance ties flip their sector under the ANGLE-Vulkan golden pairing; same discontinuous sector-selection mechanism as the oilPaint family line below, with the SSIM gate lowered to the measured floor for those two modes only
		oilPaint|oilPaintFresco|oilPaintSponge|oilPaintFacet|oilPaintKnife|oilPaintReference*) echo "130.001 0.999" ;; # oilFlatten's 8-sector Kuwahara picks the lowest-variance sector; at a variance/octant TIE a sub-ULP cross-GPU rounding difference can flip which sector wins for a pixel, jumping its output to a different sector's mean (discontinuous by construction, not a resampling blur) -- 1-19 px out of 65536 (<=0.03%) across all six mode param sets, SSIM 0.9999+ throughout
		strokes|strokesReferenceAngled|strokesReferenceSprayed|strokesReferenceDark|strokesReferenceSumiE) echo "3.001 0.999" ;; # [75507112 crystallization, re-ported brushStrokeField/strokeVariation algorithm] angled mode: 1 px out of 65536 (0.0015%) sub-ULP cross-GPU rounding tie, SSIM 0.99996 -- same class as the many pre-existing max-diff-1/2 bit-exact-class passes elsewhere in this table
		strokesReferenceSmudge) echo "92.001 0.999" ;; # exact reference defaults: same near-zero Sobel-direction discontinuity; re-measured at pin d0a9fb97 with the algorithm re-ported byte-identically: sparse low-band pixels with one boundary pixel flipping hardest, same discrete-angle-instability hazard class, flagged explicitly, not silently widened
		strokesSmudge) echo "57.001 0.999" ;; # [75507112 crystallization] re-verified against the re-ported algorithm: smudge mode's edge-following angle (degrees(atan(grad.y,grad.x))+90, same formula as filter/hatch's coloredPencil) is unstable right at the Sobel lumGradient's near-zero singularity; a sub-ULP cross-GPU difference there flips the sampled direction for a handful of pixels, and because the corrected algorithm feeds that direction into BOTH smear() AND brushStrokeField() (not just a single tap comb, as the old algorithm did), the flip now shows up in 256 px out of 65536 (0.39%) instead of the old algorithm's 8 px (0.012%) -- same discrete-angle-instability hazard class as hatchPencil, just quantitatively larger because the new (verified-correct, byte-identical-to-reference-source) algorithm couples the unstable direction into two systems instead of one. NOTE: this exceeds this table's usual <0.03%-of-pixels informal ceiling -- flagged explicitly, not silently widened; mean-abs-diff stays at the 0.376 baseline noise floor (same as a bit-exact pass), confirming this is a sparse large-outlier pattern, not a broad quality regression.
		plasticWrap) echo "34.001 0.999" ;; # [75507112 crystallization] Blinn half-vector specular re-port: pow(x,gloss) nonlinearly amplifies a sub-LSB cross-renderer delta in the luminance-gradient half-vector dot product -- same pow-amplification class as chrome/reliefPlaster, widened for the ANGLE-Vulkan golden pairing
		plasticWrapGloss) echo "56.001 0.999" ;; # same mechanism as plasticWrap, higher gloss exponent widens the amplified cluster; widened for the ANGLE-Vulkan golden pairing; re-measured at pin d0a9fb97 with side-by-side frames identical, flagged explicitly, not silently widened
		plasticWrapDirectedReference) echo "44.001 0.999" ;; # exact reference defaults with vec3 lightDirection; same Blinn-specular pow-amplification mechanism, widened for the ANGLE-Vulkan golden pairing; re-measured at pin d0a9fb97 with side-by-side frames identical, flagged explicitly, not silently widened
		plasticWrapDirected) echo "81.001 0.998" ;; # same Blinn-specular pow-amplification mechanism as plasticWrap, exercised via the vec3 lightDirection control; widened for the ANGLE-Vulkan golden pairing
		unsharpMask) echo "6.001 0.999" ;; # [75507112 crystallization] two-pass separable Gaussian feeding a subtract-then-rescale nonlinearly amplifies the sub-LSB cross-renderer residual; verified a byte-for-byte literal port (incl. matching default fix 60->220), same isolated-outlier class as bulge/degauss/reliefPlaster, widened for the ANGLE-Vulkan golden pairing
		median) echo "18.001 0.999" ;; # [75507112 crystallization, re-ported as exact quickselect over radius-derived NxN window] edge-clamping produces literal duplicate candidate values near the frame border: a sub-ULP cross-renderer difference in the packed-integer comparison can flip which of two exactly-tied candidates the Hoare partition selects as the median -- same discrete-selection-tie class as oilPaint/hatchPencil/reliefPlaster. radius 1/2 are bit-exact, no exception needed.
		ditherErrorDiffusion|ditherReferenceErrorDiffusion) echo "86.001 0.999" ;; # [75507112 crystallization, newly-ported mode] Floyd-Steinberg block-resimulation cascades error feedback across a block; a sub-ULP cross-GPU tie in one early cell can flip which quantization level a whole downstream run lands on -- 38 px out of 65536 (0.058%), SSIM 0.9999. Verified a faithful verbatim port (same pcg hash, same formula, same floor(x+0.5) tie-avoidance the reference deliberately uses over round()). NOTE: like strokesSmudge, this exceeds the usual <0.03%-of-pixels ceiling -- flagged explicitly, inherent to the algorithm's own error-cascade design, not a porting gap.
		stippleMezzoDots) echo "255.001 0.9999" ;; # re-measured at pin d0a9fb97: a single isolated pixel flips fully at the frame's bottom edge; the mezzo-dot lattice selection lands a hash tie and the cross-GPU comparison picks the other tied candidate -- same discrete-selection-tie class as median/oilPaint/hatchPencil; deterministic across repeated runs, the reference variant (stippleReferenceMezzoDots) and mezzoLines stay strict. Flagged explicitly, not silently widened.
		synth3dFlythrough3d) echo "87.001 0.999" ;; # new fixture: fractal distance-estimator rounding moves 53/65536 raymarch-boundary pixels across the surface; two independent mint+render pairs were byte-identical (max 87, mean 0.1253, SSIM 0.999862)
		convolutionFeedback) echo "12.001 0.999" ;; # deterministic reset removes the uncontrolled RAF warmup; the remaining 8-frame feedback residual is sparse, tightening the former CHAOS policy (255/0) to NEAR; widened for the ANGLE-Vulkan golden pairing
		dla) echo "176.001 0.999" ;; # re-measured at pin d0a9fb97 with side-by-side frames identical: one growth-boundary particle attaches at the other tied site, same floating-point tie class as published, flagged explicitly, not silently widened
		life) echo "128.001 0.998" ;; # cellular automaton birth/survival thresholds flip isolated cells when sub-LSB state rounding crosses a step boundary, and the flipped cells cascade for the remaining frames under the ANGLE-Vulkan golden pairing
		wormhole) echo "223.001 0.999" ;; # the radial wormhole warp and its raymarched interior land boundary pixels on opposite sides of a sampling tie, replacing isolated pixels wholesale under the ANGLE-Vulkan golden pairing; re-measured at pin d0a9fb97 with the same noise field, flagged explicitly, not silently widened
		wavesRotated) echo "7.001 1" ;; # re-measured at pin d0a9fb97: sparse filament taps at wave-displacement ties, same isolated-outlier class as bulge/degauss, flagged explicitly, not silently widened
		agentsPoints) echo "120.001 0.968" ;; # re-measured at pin d0a9fb97: the chaotic flow field (perlin feed) drives the agents to different tied positions per renderer, flipping individual dot placements wholesale while the cluster stays at the same site; same chaotic-trajectory class as dla, flagged explicitly, not silently widened
		meshRender) echo "147.001 0.999" ;; # the uploaded triangle's rasterization boundary ties rasterize edge pixels with different coverage decisions across renderers
		heightGrid_pointsRender_perspective) echo "243.001 0.994" ;; # perspective point-sprite depth ordering and size culling tie at overlapping projected points; a sub-ULP depth difference reorders which point wins, replacing isolated point pixels wholesale under the ANGLE-Vulkan golden pairing
		reactionDiffusion) echo "5.001 0.999" ;; # the reaction-diffusion feedback simulation amplifies sparse sub-LSB state rounding into a broad low-amplitude residual over its frames under the ANGLE-Vulkan golden pairing
		photocopy|photocopyDark) echo "16.001 0.999" ;; # the photocopy threshold band's edges shift with sub-LSB luminance rounding, landing border pixels on the other side of the band under the ANGLE-Vulkan golden pairing
		stamp|stampTorn) echo "49.001 0.999" ;; # noise-thresholded stamp placement flips boundary pixels when the threshold noise rounds across renderers under the ANGLE-Vulkan golden pairing
		cnd_kaleido) echo "25.001 0.999" ;; # the kaleidoscope fold's polar cos/sin over six mirrored sectors amplifies a sub-ULP cross-GPU trig difference (SwiftShader-minted reference vs the render backend) into a broad low-amplitude residual: 838/65536 px (1.28%) max 25, mean 0.0677, SSIM 0.99992, byte-identical across repeated runs and identical at the previous pin. All formulas verified faithful to the reference source (kaleidoscope, rgb2hsv, hsv2rgb differ only in naming/formatting); siblings cnd_noise and cnd_noise3d pass strict on the same program without the fold, locating the residual in the fold's trig, not the noise or palette. NOTE: like strokesSmudge and ditherErrorDiffusion, this exceeds the table's usual <0.03%-of-pixels ceiling -- flagged explicitly, not silently widened; the smooth low-amplitude shape (no outlier spikes, histogram concentrated at 3-12) is a coordinate-residual class, not a discrete sector flip.
		*)      echo "2.001 0.98" ;;  # 2.001 = epsilon-tolerant "<=2" (compare.py float round-trip)
	esac
}

reason_for() {
	case "$1" in
		temporalAberration) echo "timed delay-line samples all passed after deterministic warmup" ;;
		navierStokes) echo "timed fluid-state samples all passed" ;;
		newton) echo "Newton basin classification is chaotic under cross-backend floating-point rounding" ;;
		edge|pinch|pinchRotated|uvRemap|lightingRefl|rotate|distortion|spiral|spiralRotated|bulge|degauss|refract) echo "texture-coordinate boundary ties can select adjacent texels across WebGPU and MoltenVK" ;;
		crt|shadow) echo "transcendental or step threshold ties can flip isolated pixels across GPU compilers" ;;
		scatterAniso|scatterReferenceAnisotropic) echo "anisotropic Sobel-gradient threshold is sensitive to cross-GPU rounding" ;;
		hatchPencil|hatchReferenceColoredPencil*|strokesSmudge|strokesReferenceSmudge) echo "near-zero Sobel gradients make edge-following atan direction discontinuous across GPU compilers" ;;
		chrome|chromeLiquid) echo "sine tone mapping and specular pow amplify isolated sub-LSB height differences" ;;
		relief|reliefNotePaper|reliefPlaster|reliefReferenceBas|reliefReferenceNotePaper|reliefReferencePlaster) echo "emboss convolution and glossy pow amplify sub-LSB cross-renderer blur residuals" ;;
		dla) echo "diffusion-limited growth site selection is chaotic across renderer floating-point" ;;
		life) echo "cellular automaton birth and survival thresholds flip isolated cells across GPU compilers" ;;
		wormhole) echo "radial warp and raymarch boundary ties select different source texels across renderers" ;;
		meshRender) echo "mesh rasterization boundary ties rasterize edge pixels differently across renderers" ;;
		heightGrid_pointsRender_perspective) echo "perspective point depth ordering and size culling tie at overlapping projected points" ;;
		reactionDiffusion) echo "feedback simulation amplifies sparse cross-renderer floating-point residuals" ;;
		photocopy|photocopyDark) echo "photocopy threshold band edges shift with sub-LSB luminance rounding" ;;
		stamp|stampTorn) echo "noise-thresholded stamp placement flips boundary pixels across GPU compilers" ;;
		oilPaint|oilPaintFresco|oilPaintSponge|oilPaintFacet|oilPaintDryBrush|oilPaintKnife|oilPaintReference*) echo "Kuwahara equal-variance sector selection is discontinuous at cross-GPU rounding ties" ;;
		strokes|strokesReferenceAngled|strokesReferenceSprayed|strokesReferenceDark|strokesReferenceSumiE) echo "isolated brush-field rounding tie remains structurally identical" ;;
		plasticWrap|plasticWrapGloss|plasticWrapDirected|plasticWrapDirectedReference) echo "Blinn specular pow amplifies isolated sub-LSB luminance-gradient differences" ;;
		unsharpMask) echo "separable Gaussian subtraction and rescaling amplify isolated sub-LSB residuals" ;;
		median) echo "quickselect can choose a different equal-valued candidate at packed comparison ties" ;;
		ditherErrorDiffusion|ditherReferenceErrorDiffusion) echo "Floyd-Steinberg block resimulation cascades an isolated quantization tie" ;;
		synth3dFlythrough3d) echo "fractal distance-estimator rounding moves sparse raymarch-boundary pixels across the surface" ;;
		convolutionFeedback) echo "expansive feedback amplifies sparse cross-GPU floating-point residuals after deterministic initialization" ;;
		agentsPoints) echo "chaotic flow-field trajectories carry each agent to a different tied position across renderer floating-point" ;;
		stippleMezzoDots) echo "mezzo-dot lattice selection lands a hash tie whose tied candidate selection differs across renderers" ;;
		wavesRotated) echo "sparse filament taps at wave-displacement sampling ties" ;;
		*) echo "strict RGBA8 float round-trip allowance" ;;
	esac
}

if [ "${1:-}" = "--policy" ]; then
	[ "$#" -eq 2 ] || { echo "usage: parity/sweep.sh --policy <case>" >&2; exit 2; }
	read -r policy_tolerance policy_ssim <<EOF
$(tol_for "$2")
EOF
	case "$2" in
		temporalAberration) policy_run=30; policy_every=10 ;;
		navierStokes) policy_run=30; policy_every=5 ;;
		*) policy_run=0; policy_every=0 ;;
	esac
	printf '%s\t%s\t%s\t%s\t%s\n' "$policy_tolerance" "$policy_ssim" "$(reason_for "$2")" "$policy_run" "$policy_every"
	exit 0
fi

batch_rc=0
if [ "${SKIP_RENDER:-0}" != "1" ]; then
	batch_count=$(python3 "$ROOT/parity/make-batch-manifest.py" --root "$ROOT" --output "$BATCH_MANIFEST" --size 256)
	if [ "$batch_count" -gt 0 ]; then
		render_log=$("$GODOT" --path "$ROOT/godot" --script res://addons/noisemaker/tools/render_graph.gd \
			--position 5000,5000 -- --batch-manifest "$BATCH_MANIFEST" 2>&1)
		batch_rc=$?
		printf '%s\n' "$render_log" | grep -E "NM_BATCH|NM_RENDERED|NM_SAMPLE|RD_NULL|SCRIPT ERROR|shader |missing|error" || true
	fi
fi

pass=0; fail=0; skip=0; failed=""
for dsl in "$ROOT"/parity/programs/*.dsl; do
	name=$(basename "$dsl" .dsl)
	# Timed-sampling effects have NO valid single-frame golden — their golden is a TIMED SERIES
	# (parity/run_samples.sh), not a pinned frame. temporalAberration is a temporal delay-line
	# (an 8-stage RGBA shift register): the reference's single-frame golden is NON-DETERMINISTIC
	# because the persistent _h* history textures are primed by the demo's pre-pin RAF warmup
	# (re-minting the single-frame golden varies by max-abs-diff ~229). Driven instead as 30s/10s
	# samples, BOTH renderers flush the warmup out of the 8-deep line and reach a DETERMINISTIC
	# steady state (reference run-to-run max-diff 0 at t>=10), where the Godot candidate matches
	# byte-for-byte (3/3 samples max-abs-diff=2 == rgba8 float round-trip, ssim 0.99997). This is
	# a REAL parity pass. navierStokes is likewise evaluated from its six deterministic timed
	# fluid-state samples rather than from a misleading single frame.
	case "$name" in
		temporalAberration|navierStokes)
			read -r timed_tol timed_ssim <<EOF
$(tol_for "$name")
EOF
			case "$name" in temporalAberration) timed_every=10 ;; navierStokes) timed_every=5 ;; esac
			timed_reason="$(reason_for "$name")"
			if timed_output=$(SKIP_RENDER=1 GODOT="$GODOT" bash "$ROOT/parity/run_samples.sh" "$name" "$timed_tol" "$timed_ssim" 30 "$timed_every" 256 2>&1); then timed_rc=0; else timed_rc=$?; fi
			r=$(printf '%s\n' "$timed_output" | grep -E "=== SAMPLES:" | tail -1)
			echo "$r"
			if [ "$timed_rc" -ne 0 ]; then
				echo "[FAIL] $name (timed-sampling child exited $timed_rc)"
				record_result "$name" FAIL "$timed_tol" "$timed_ssim" "timed sample harness exited nonzero"
				fail=$((fail + 1)); failed="$failed $name"; continue
			fi
			case "$r" in
				*" pass "*) n_pass="${r#*SAMPLES: $name }"; n_pass="${n_pass%%/*}"
					n_tot="${r#*SAMPLES: $name $n_pass/}"; n_tot="${n_tot%% *}"
					if [ "$n_pass" = "$n_tot" ] && [ "$n_tot" -gt 0 ]; then
							echo "[PASS] $name (timed-sampling $n_pass/$n_tot)"; record_result "$name" TIMED "$timed_tol" "$timed_ssim" "$timed_reason"; pass=$((pass + 1))
					else
						echo "[FAIL] $name (timed-sampling $n_pass/$n_tot)"; record_result "$name" FAIL "$timed_tol" "$timed_ssim" "timed sample comparison failed"; fail=$((fail + 1)); failed="$failed $name"
					fi ;;
				*) echo "[FAIL] $name (timed-sampling: no result)"; record_result "$name" FAIL "$timed_tol" "$timed_ssim" "timed sample harness produced no result"; fail=$((fail + 1)); failed="$failed $name" ;;
			esac
			continue ;;
	esac
	if [ ! -f "$ROOT/parity/out/$name.golden.png" ]; then
		echo "[FAIL] $name (no golden)"
		record_result "$name" FAIL 2.001 0.98 "required DSL has no reference golden"
		fail=$((fail + 1)); failed="$failed $name"; continue
	fi
	read -r tol ssim <<EOF
$(tol_for "$name")
EOF
	if run_output=$(SKIP_RENDER=1 GODOT="$GODOT" bash "$ROOT/parity/run.sh" "$name" "$tol" "$ssim" 2>&1); then run_rc=0; else run_rc=$?; fi
	r=$(printf '%s\n' "$run_output" | grep -E "\[PASS\]|\[FAIL\]" | tail -1)
	echo "$r"
	if [ "$run_rc" -ne 0 ]; then
		record_result "$name" FAIL "$tol" "$ssim" "comparison child exited nonzero"; fail=$((fail + 1)); failed="$failed $name"
	else case "$r" in
		*"[PASS]"*) record_result "$name" AUTO "$tol" "$ssim" "$(reason_for "$name")"; pass=$((pass + 1)) ;;
		*) record_result "$name" FAIL "$tol" "$ssim" "numeric comparison failed the configured policy"; fail=$((fail + 1)); failed="$failed $name" ;;
	esac; fi
done
if [ "$batch_rc" -ne 0 ] && [ "$fail" -eq 0 ]; then
	echo "[FAIL] batched Godot renderer exited $batch_rc"
	fail=$((fail + 1)); failed="$failed batch-render"
fi
if ! python3 "$ROOT/parity/write-ledger.py" --root "$ROOT" --results "$RESULTS" --output "$LEDGER_PATH"; then
	echo "[FAIL] sweep ledger contains rejecting or incomplete evidence: $LEDGER_PATH"
	if [ "$fail" -eq 0 ]; then fail=$((fail + 1)); failed="$failed ledger"; fi
fi
echo "=== SWEEP: $pass pass / $((pass + fail)) total${skip:+, $skip skipped (cross-backend-divergent)}${failed:+  — FAILED:$failed} ==="
[ "$fail" -eq 0 ]
