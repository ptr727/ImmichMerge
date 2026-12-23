# ImmichMerge Domain Knowledge <!-- omit from toc -->

This document records the science behind ImmichMerge: what was asked, how it was tested, what was found, and what was rejected.
It explains why the tool works the way it does, and it keeps past results available for comparison.
The [architecture document][architecture] is the specification, and it holds the full detail behind many of the results here.

## Table of Contents <!-- omit from toc -->

- [How to Read the Evidence](#how-to-read-the-evidence)
- [Merging People](#merging-people)
  - [The Problem](#the-problem)
  - [Existing Tools](#existing-tools)
  - [Comparing Two People](#comparing-two-people)
  - [Searching Without Approximation](#searching-without-approximation)
  - [Grouping Unnamed People](#grouping-unnamed-people)
  - [Limits of the People Research](#limits-of-the-people-research)
- [Finding Sideways Photos](#finding-sideways-photos)
  - [The Detector](#the-detector)
  - [A Classifier Trained on Public Photos](#a-classifier-trained-on-public-photos)
  - [Ready-Made Rotation Models](#ready-made-rotation-models)
  - [Limits of the Orientation Research](#limits-of-the-orientation-research)
- [Finding Duplicate Photos](#finding-duplicate-photos)
  - [What Counts as a Copy](#what-counts-as-a-copy)
  - [What an Existing Tool Showed](#what-an-existing-tool-showed)
  - [The Methods Compared](#the-methods-compared)
  - [How the Pairs Were Labeled](#how-the-pairs-were-labeled)
  - [Results](#results)
  - [Running the Models](#running-the-models)
  - [A Direction Not Yet Tested](#a-direction-not-yet-tested)
  - [Pairs Answered in the Tool](#pairs-answered-in-the-tool)
  - [Limits of the Duplicate Research](#limits-of-the-duplicate-research)
- [Tried and Not Used](#tried-and-not-used)
- [Open Questions](#open-questions)
- [Repeating the Experiments](#repeating-the-experiments)

## How to Read the Evidence

Each result here rests on one of these kinds of evidence, and the text says which.

| Evidence | What it can show | What it cannot show |
| --- | --- | --- |
| Source reading | What Immich or another tool does, at the version read | How often it matters in practice |
| Synthetic data | Whether an algorithm is correct, since every true answer is known | Accuracy on real photos |
| Public photos | A result anyone can repeat | How one user's own library behaves |
| A copy of a real library | Behavior on real photos | A general figure, since it is one library |
| Judgment | A choice where no measurement decides | Anything beyond the reason given |

These rules apply to every experiment.

- **Measure before building.** A script measures a new detector before the feature that needs it is built.
- **Read only.** An experiment writes nothing to Immich, and it runs against a disposable copy, never a live library.
- **Publish rates, not contents.** A result from a real library enters this repository only as an aggregate, with no photo, name, path, or id.
- **Prefer precision to recall.** A missed match leaves work for later, and a wrong match can cause a bad merge.
- **Keep a person in the loop.** The tool proposes and the user decides, so a measured rate sets what is shown and never replaces the review.
- **State what was not measured.** Each section ends with its limits.

## Merging People

### The Problem

Immich turns each detected face into a vector of 512 numbers, and it groups faces whose vectors are close.
The cosine distance between two vectors says how alike the faces are, and a smaller distance means more alike.

A strict maximum distance, such as 0.3, rarely mixes two people.
The cost is that it splits one real person into many Immich people.
A loose maximum makes fewer splits and more mixed people, which are harder to repair.
So ImmichMerge assumes a strict distance, and makes merging the splits fast and safe.

### Existing Tools

These findings come from reading each tool's source and documentation, and the architecture document's [survey][architecture-survey] holds the full list.

- **Immich's merge view** allows a few people per merge, and ranks by one face per person.
- **immich-power-tools** compares one face of the source person, and returns 12 matches that are not sorted by distance.
- **Other face tools** lacked a candidate search by distance, a full view of the photo, or both.

None offered every candidate at a chosen distance, checked against the real photo, and merged in one action.

### Comparing Two People

**Question:** what is the distance between two people who each have many faces?

This was decided by reasoning and by reading Immich's source, and the methods were not measured against each other.

| Method | Decision |
| --- | --- |
| Average each person's faces into one vector | Rejected. One average cannot represent a person whose photos span decades |
| Compare one representative face | Rejected. This is the weakness found in the existing tools |
| Take the closest pair of faces | Chosen. It is the test Immich's own recognition applies |

With the closest pair, a candidate under Immich's limit is one that Immich would have joined, had its approximate search not missed it.
The slider then means the same as Immich's own setting, so the tool shows the distance and never a percentage.

One close pair can still mislead, so each candidate also carries evidence that does not come from the distance.

- **Shared photos:** one person rarely appears twice in a photo, so a shared photo warns of two different people.
- **Matching faces:** the number of the candidate's faces within the distance.
- **Known companions:** the named people who appear in the candidate's photos.

### Searching Without Approximation

**Question:** can an exact search be fast enough for a person with tens of thousands of faces?

An approximate index can miss matches, and missed matches are what the tool exists to find.
So the search compares every face, and it skips work only where the result cannot change.

For a large person, the search picks up to 256 spread-out faces as exemplars and records the radius each one covers.
Cosine distance does not obey the triangle inequality.
The bound therefore uses the Euclidean distance between unit vectors, which is `sqrt(2d)` for a cosine distance `d`.
A face that cannot be within the limit is skipped, and every remaining face is compared exactly.

On synthetic data, with 348,000 faces on a 64-core host:

| Faces of the chosen person | Distance limit | Seconds |
| --- | --- | --- |
| 1,934 | 0.3 | 0.6 to 1.0 |
| 1,934 | 0.6 | 0.9 to 1.0 |
| 35,030 | 0.3 | 1.5 to 2.6 |
| 35,030 | 0.6 | 13.5 to 18.6 |

- **The saving comes at strict limits.** At 0.6, nearly every face remains after the first pass.
- **More exemplars did not help.** With 1,024 of them the first pass took about 9 s and skipped nothing more.

The whole result goes to the browser once, so moving the slider needs no new search.
`scripts/bench_candidates.py` repeats the measurement, and the architecture document's [Candidate Engine][architecture-candidate] holds the detail.

### Grouping Unnamed People

**Question:** how can the tool find splits of a person nobody has named, with no person to start from?

Two methods were compared on synthetic data, where every face's true identity is known.

- **Single linkage:** two people share a group when a chain of close pairs joins them.
- **Majority:** a person joins a group only when it is close to more than half of the members so far.

| Distance limit | Method | Precision | Recall | Mixed groups |
| --- | --- | --- | --- | --- |
| 0.30 | Majority | 1.000 | 1.000 | 0 |
| 0.30 | Single linkage | 1.000 | 1.000 | 0 |
| 0.45 | Majority | 0.908 | 0.959 | 11 |
| 0.45 | Single linkage | 0.722 | 1.000 | 15 |

- **Single linkage chains look-alikes.** At 0.45, one person close to two others pulls strangers into one group.
- **Majority is the default**, since it makes far fewer wrong pairs for a small loss of recall.
- **The default limit is 0.30**, where both methods were exact on this data.
- **The limit stops at 0.5**, since at 0.60 both methods merged look-alikes.

The architecture document's [Groups of Unnamed People][architecture-groups] holds the method and its cost.

### Limits of the People Research

- The grouping figures come from generated vectors, so they compare the methods and do not predict accuracy on real faces.
- No published measurement says how often a candidate at a given distance is the same real person.
- The user's review is therefore a required step, and not a formality.

## Finding Sideways Photos

A sideways photo hides faces from detection, and it hides a copy from duplicate search.
So orientation is fixed before people or photos are merged.

### The Detector

**Question:** can the image vectors Immich already stores show that a photo is sideways?

Immich stores one CLIP vector per photo for its smart search.
A small linear classifier on those vectors predicts the turn, which needs no new model in the image.
It works in two stages, since one vector alone is a weak signal.

1. Score every stored vector, and keep the photos that look turned.
2. Encode each of those at all four quarter turns, and let the four answers choose the turn.

On a copy of one real library, with photos turned on purpose:

| Measure | Result |
| --- | --- |
| Right turn from one image, where chance is 25% | 70.3% |
| Right turn from all four turns compared | 98.5% |
| Turned photos kept by the first stage | 95.1% |
| Upright photos kept by the first stage | 4.0% |

**Comparing all four turns is what makes the detector usable.**
Wrong proposals also had low confidence, with a median of 0.457 against 0.999 for the correct ones.

An external script and a second model inside the image were both considered.
The script would need manual work after every import, and the model would add a large runtime.
Immich's own machine-learning service does the encoding instead.
Its vectors can still differ from the stored ones, so each scan first checks that they match.

### A Classifier Trained on Public Photos

**Question:** can one classifier ship with the tool, so that a user's library needs no training?

Classifiers were trained on [Open Images][open-images-link] photos recorded as CC BY 2.0, one for each common CLIP model.
The bar for shipping one was fixed before the test, so the result could not move it.

| Measure | `ViT-B-32__openai` | `ViT-B-16-SigLIP2__webli` | `ViT-SO400M-16-SigLIP2-384__webli` |
| --- | --- | --- | --- |
| Right turn from one image | 56.8% | 60.0% | 62.1% |
| Right turn from all four turns | 90.4% | 91.4% | 91.6% |
| Turned photos kept by the first stage | 83.4% | 86.2% | 86.8% |
| Upright photos kept by the first stage | 13.8% | 10.7% | 10.2% |

- **No classifier ships yet.** The bar compares it with local training on a real library, and that test has not run.
- **More training photos did not help much.** On the two smaller models, 4,000 photos gained less than 1 point over 1,000.
- **The model files matter.** One model's two published revisions gave different vectors, so a classifier has to name the revision it was trained on.

### Ready-Made Rotation Models

**Question:** can a published rotation model replace a classifier the project trains and keeps up to date?

Tested on 2026-12-22, for [issue 311][issue-311].
A rotation model reads the picture itself, so one model serves every install, whatever CLIP model Immich runs.
The cost is a fetch and a model run for every photo, where the classifier's first stage reads vectors Immich already stores.

These models were run from their published ONNX files, on the CPU.

| Model | License of the weights | Training photos | File |
| --- | --- | --- | --- |
| [RightWayUp][rightwayup-link] Fast | Apache-2.0 | Listed one by one, nearly all CC BY | 24 MB |
| RightWayUp Max | Apache-2.0 | The same lists | 312 MB |
| [TinyLens Small][tinylens-small-link] | Apache-2.0 | Open Images, document pages, manga, and generated pictures | 88 MB, or 22 MB in 8-bit |
| [TinyLens Base][tinylens-base-link] | Apache-2.0 | The same sources | 90 MB |
| [DuarteBarbosa v2][duarte-link] | MIT | COCO, two Kaggle sets, and undisclosed personal photos | 81 MB |
| [PaddleOCR][paddle-link] document orientation | Apache-2.0 | Not stated | 7 MB |

- **Every one of these licenses allows shipping the weights**, as long as the license text and any notice go with them.
- **The training photos differ more than the licenses do.**
  Most COCO photos forbid commercial use or changes, and whether that reaches a trained model is unsettled.
  TinyLens has to credit the manga set it used.
- **Only RightWayUp publishes the list of its training photos.**
  It names 283 of the photos tested here, so the results below leave those out for every method.

The test photos are the ones the classifiers were scored on: 775 held out as upright, and 1,917 recorded as needing a turn.
"Turned copies" are the upright photos at all four quarter turns.
"One look" takes the model's answer for the photo as stored, and "four looks" compares all four quarter turns.
The RightWayUp and TinyLens Base scores are from 8-bit files, and the rest are from full-precision files.

| Method | Turned copies, right turn | Upright, turn proposed | Needing a turn, recorded turn proposed |
| --- | --- | --- | --- |
| Classifier for `ViT-B-32__openai`, both stages | 76.3% | 5.5% | 55.7% |
| Classifier for `ViT-B-16-SigLIP2__webli`, both stages | 78.7% | 5.8% | 45.8% |
| Classifier for `ViT-SO400M-16-SigLIP2-384__webli`, both stages | 79.7% | 5.3% | 43.7% |
| RightWayUp Fast, one look | 94.5% | 4.3% | 83.8% |
| RightWayUp Fast, four looks | 94.8% | 5.2% | 84.7% |
| RightWayUp Fast, one look at the thumbnail, by OpenCV | 94.6% | 5.0% | 83.6% |
| RightWayUp Max, one look | 96.5% | 3.0% | 86.7% |
| TinyLens Small, one look | 92.0% | 8.1% | 73.7% |
| TinyLens Small, four looks | 93.0% | 7.0% | 74.2% |
| TinyLens Base, one look | 93.1% | 6.5% | 75.1% |
| DuarteBarbosa v2, one look | 91.3% | 8.9% | 78.3% |
| DuarteBarbosa v2, four looks | 92.3% | 7.7% | 78.0% |
| PaddleOCR, one look | 63.6% | 32.8% | 49.2% |

- **One look by a photo model finds many more turned photos than both stages of the classifier.**
  The first stage loses the photo before the second stage can compare its turns.
- **Only RightWayUp Fast and Max also proposed fewer turns on upright photos.**
  For RightWayUp Fast that gain is about 1 point, which 775 photos cannot confirm.
- **Four looks add little to a rotation model**, so its cost is one run for each photo.
- **The small stored thumbnail is enough.**
  RightWayUp Fast, TinyLens Small, and DuarteBarbosa v2 each scored within 1 point of their result on the larger photo.
- **PaddleOCR reads documents, not photos**, as its description says.

Combinations were scored on the same photos, with one look by each model.
A pair proposes a turn where both models name the same one, and sends a disagreement to review.

| Combination | Upright, turn proposed | Upright, sent to review | Needing a turn, recorded turn proposed | Needing a turn, sent to review |
| --- | --- | --- | --- | --- |
| DuarteBarbosa v2 and TinyLens Small | 3.9% | 7.1% | 69.0% | 19.3% |
| DuarteBarbosa v2 and RightWayUp Fast | 2.3% | 7.7% | 74.5% | 16.2% |
| `ViT-B-32__openai` first stage, then RightWayUp Fast | 2.5% | none | 65.5% | none |
| `ViT-SO400M-16-SigLIP2-384__webli` first stage, then RightWayUp Fast | 2.2% | none | 56.6% | none |

- **Two models that agree are wrong less often.**
  The price is a second model run, and a review queue of about 7% of the upright photos.
- **The classifier as a first pass saves model runs and loses turned photos.**
  It passes only 65% to 75% of the photos recorded as needing a turn.

Cost was timed on one amd64 server CPU, as the median over 40 photos, without reading the photo.

| Model | Runtime | One thread | Four threads |
| --- | --- | --- | --- |
| RightWayUp Fast, 8-bit | OpenCV | 64 ms | 46 ms |
| RightWayUp Fast, 8-bit | ONNX Runtime | 39 ms | 33 ms |
| RightWayUp Max, 8-bit | ONNX Runtime | 874 ms | 378 ms |
| TinyLens Small, full precision | OpenCV | 128 ms | 59 ms |
| TinyLens Small, 8-bit | ONNX Runtime | 64 ms | 41 ms |
| TinyLens Base, 8-bit | ONNX Runtime | 358 ms | 134 ms |
| DuarteBarbosa v2, full precision | OpenCV | 204 ms | 71 ms |
| DuarteBarbosa v2, full precision | OpenVINO | 100 ms | 28 ms |
| PaddleOCR | OpenCV | 5 ms | 3 ms |

- **The image needs no new runtime.**
  OpenCV is already in it for both platforms, and it ran RightWayUp Fast from the 24 MB file with matching scores.
- ONNX Runtime would add about 75 MB to the image, and OpenVINO about 180 MB.
- Both publish wheels for amd64 and arm64 on Python 3.14.
- At one thread, RightWayUp Fast takes about 1.8 hours of model time for 100,000 photos.

**Recommendation:** replace the classifier with RightWayUp Fast, with one look at the stored thumbnail, run by OpenCV.
Of the models under 100 MB, it found the most turned photos and proposed the fewest turns on upright ones.
It also ends the work of training a classifier for each CLIP model and revision.
Two checks come before adopting it: a read-only test on a copy of a real library, and a timing on arm64.
The maintainer has not decided yet, and [issue 227][issue-227] stays open until then.

### Limits of the Orientation Research

- **Public photos recorded as sideways scored lower than photos turned on purpose.**
  The first stage kept 64% to 75% of them, and the detector gave 56% to 67% the recorded turn.
  Some recorded turns look wrong, so these figures understate the detector by an unknown amount.
- The library test used only photos turned on purpose, so accuracy on a library's own sideways photos is unknown.
- It covered one CLIP model on one library.
- The ready-made rotation models were tested on public photos only, with no photo from a real library.
- They learned from photos of the same kind as the test photos, so a family library can score lower.
  The authors of RightWayUp also tuned and tested on photos from the same Open Images sets.
- Where TinyLens Small and DuarteBarbosa v2 agree, 12.5% of the photos recorded as needing a turn go against the record.
  A look at 96 of those found many recorded turns that seem wrong, so every method is understated.
- The model timings are from one shared amd64 server, and arm64 was not timed.

The architecture document's [CLIP Detector][architecture-clip] and [Shipped Classifiers][architecture-shipped] hold the full method and results.

## Finding Duplicate Photos

This research is in progress.
The Duplicates page proposes pairs and records a user's answers on them, and merging copies is not built yet.
The plan and its decisions are in [issue 326][issue-326], and the benchmark is [issue 327][issue-327].

### What Counts as a Copy

Copies of one photo differ in ways that need different tests, so the benchmark scores each kind separately.

| Kind | Meaning |
| --- | --- |
| Identical | The same picture, with a different file or different metadata |
| Resized | A smaller or recompressed version |
| Graded | A version with changed color or tone |
| Cropped | A version that holds only part of the picture |
| Rotated | The same picture at another quarter turn |
| Unaligned | A copy the alignment could not measure, so its misses stay visible |
| Control | Two different photos that look alike, such as two shots seconds apart |

The controls decide the result.
Two shots of one scene can look more alike than a photo and its edited copy, and merging those two shots loses a photo.

### What an Existing Tool Showed

[Immich Deduper][deduper-link] compares whole-image vectors from ResNet152, a model trained to classify images.
It was measured first, on known copies in a real library.
This was a separate set of labeled pairs, so these rates do not compare directly with the results below.
Its vectors were recomputed from one image source and compared at all four quarter turns, with the cutoff above every control.

| Kind | Caught |
| --- | --- |
| Identical | 97% |
| Resized | 53% |
| Graded | 12% |

- **Turning matters.** Compared at one orientation, a sideways copy never pairs with its upright twin.
- **The image source matters.** Vectors made from a thumbnail and from a larger preview of one photo pair poorly.
- **One whole-image vector is not enough** for resized and graded copies.
- **A vector database is not the missing part.** It finds near vectors quickly, and the model alone decides what is near.

At this scale, comparing every vector directly takes minutes, so the design adds no vector database.

### The Methods Compared

| Method | What it compares |
| --- | --- |
| CLIP | The vector Immich already stores for smart search |
| Hash | A 63-bit perceptual hash, at the best of four quarter turns |
| Signature | A small gray version of the picture, at the best of four quarter turns |
| Mean | The average of the hash and signature scores |
| [SSCD][sscd-link] | A model trained to detect copies |
| [DINOv2][dinov2-link] | A general vision model that is strong on near-duplicates |

`scripts/duplicate_bench.py` scores a list of labeled pairs, and it reads Immich without writing to it.
A method's cutoff is the highest score any control reaches, and a pair is caught only above it.
That is strict on purpose, since it reports what a method catches with no wrong match in the set.

### How the Pairs Were Labeled

A label that comes from a method under test makes that method look better than it is.
So the labels came from a separate comparison, although it shares one idea with the signature, as the limits below say.

1. **Candidates came from several sources:** capture time, file name, thumbnail hash, and Deduper's ResNet vectors.
   No candidate was chosen by its CLIP distance.
2. **Each pair was aligned.** Matching details were found in both previews with SIFT, and one picture was laid over the other.
3. **The aligned pictures were compared tile by tile.** A copy agrees in nearly every tile, and a second shot does not.
4. **Controls needed more evidence:** a capture time at least one second apart and a different file name.
   Their tiles also had to disagree clearly, or the two pictures could not be aligned at all.
5. **The pairs that set the cutoffs were checked by eye**, with the hardest graded pairs.

The checked labels held, apart from a few borderline ones.

The results were then recomputed under stricter labels, to see how far they depend on the labeling.

- **Without the controls whose tiles were never compared**, no rate moved by more than 8 points.
- **With only copies taken in the same second**, no rate moved by more than 13 points, and the resized rates moved most.

No conclusion below changed in either case.

### Results

These come from a copy of one real library, measured on 2026-12-22.
The first table allows no control through.
Cropped pairs are shown apart from other graded pairs, because the two behave differently.

| Method | Identical | Resized | Graded | Cropped | Rotated |
| --- | --- | --- | --- | --- | --- |
| CLIP | 100% | 27% | 0% | 0% | 0% |
| Hash | 0% | 0% | 0% | 0% | 0% |
| Signature | 100% | 65% | 13% | 0% | 100% |
| Mean | 100% | 55% | 16% | 0% | 100% |
| SSCD | 100% | 75% | 20% | 0% | 93% |
| DINOv2 | 100% | 45% | 41% | 0% | 100% |

The second table lets 1% of the controls through.

| Method | Identical | Resized | Graded | Cropped | Rotated |
| --- | --- | --- | --- | --- | --- |
| CLIP | 100% | 49% | 8% | 0% | 0% |
| Hash | 100% | 55% | 17% | 0% | 100% |
| Signature | 100% | 91% | 74% | 0% | 100% |
| Mean | 100% | 84% | 53% | 0% | 100% |
| SSCD | 100% | 96% | 59% | 3% | 100% |
| DINOv2 | 100% | 47% | 61% | 0% | 100% |

- **CLIP finds candidates and cannot confirm them.**
  A CLIP score of 0.90 or more includes 86% of the cropped copies and every other copy, and also 86% of the controls.
- **The hash cannot stand alone.** Some pairs of different shots have the same hash, so no cutoff separates them.
- **Comparing all four quarter turns finds rotated copies.** The rotated pairs here had no crop and no marked color change, so a copy with both kinds of change is untested.
- **The signature scores best of the simple checks once 1% of controls are let through.** At a strict cutoff it misses most graded copies.
- **The two models are not a clear gain.**
  DINOv2 catches the most graded copies at the strict cutoff.
  Once 1% of controls are let through, the signature catches more of them than either model.
- **No method here catches crops reliably.** The likely reason is that each compares one summary of a whole view, and a crop changes that view.
- **The strict cutoff is sensitive.** A borderline control sets the signature's, and without the borderline pairs its graded rate rises from 13% to 26%.

The script prints the strict cutoffs.
The 1% cutoffs and the split between graded and cropped came from a one-off analysis of its scores, and no command repeats them.

### Running the Models

SSCD and DINOv2 were converted to OpenVINO and run on an amd64 CPU, at all four quarter turns.
The recipe is on [issue 327][issue-327], and arm64 is not checked yet.
Each model adds a large file and a slow pass over the library.
So it has to beat the simple checks clearly to be worth adding.

### A Direction Not Yet Tested

The alignment used for labeling also handles crops, turns, and color changes, with no neural network.
That makes it a promising way to confirm the candidates CLIP finds.
**These pairs cannot test it**, because it made their labels.
It needs pairs labeled in another way, such as a user's own answers while reviewing.

### Pairs Answered in the Tool

The tool proposes pairs and the user answers same, different, or skip, without seeing what any method said.
A skip shows nothing, and an answer changed after the verdicts were shown is left out of the export.
So every exported answer was given blind, is independent of the alignment, and can test it.
The pairs were proposed by CLIP and by Immich's duplicate groups, which also rest on CLIP vectors.
So CLIP's own rates on them are biased.
The category of an answered pair comes from the alignment's measures, so only the same or different label is independent of it.
No result from these pairs is recorded yet.

### Limits of the Duplicate Research

- The controls are deliberately hard, so the rates do not predict wrong matches across a whole library.
- **The labels favor the signature.** The alignment and the signature both compare gray levels.
  So the signature's lead over the models may be partly an effect of the labeling.
- **The hardest pairs are missing on both sides.** Pairs with middling agreement were left out, so the real rates are probably lower.
- **A few labels may be wrong.** A second shot that matches in nearly every tile would be labeled a copy.
  A copy that could not be aligned could be labeled a control.
- There are fewer rotated and cropped pairs than others, so those rates are less certain.
- The previews were compared, not the original files.
- It is one library.

## Tried and Not Used

| Idea | Why not |
| --- | --- |
| One average vector per person | Fails when a person's photos span decades |
| Approximate search for candidates | Can miss the matches the tool exists to find |
| Similarity shown as a percentage | Does not match the unit of Immich's own setting |
| Single linkage as the grouping default | Chains look-alikes into one group |
| An external script for sideways photos | Needs manual work after every import |
| A new machine-learning runtime for orientation | Adds 75 MB or more, and OpenCV in the image runs a rotation model |
| A vector database for duplicates | Adds a container and no accuracy |
| CLIP alone to confirm a duplicate | Cannot tell a copy from a second shot |
| A perceptual hash alone | Different shots can share one hash |

## Open Questions

- Do the simple checks and a model catch more copies together than either does alone? See [issue 336][issue-336].
- Does alignment confirm copies reliably on pairs it did not label?
- Does a classifier trained on public photos match one trained on a user's library? See [issue 227][issue-227].
- Does RightWayUp Fast do as well on a real library, and how fast is it on arm64? See [issue 311][issue-311].

## Repeating the Experiments

The [operations document][operations-tools] says how to run each script and what it needs.

| Script | Experiment |
| --- | --- |
| `scripts/bench_candidates.py` | Candidate search speed on synthetic data |
| `scripts/clip_spike.py` | Sideways photo detection on a library copy |
| `scripts/turn_classifier.py` | Classifier training and scoring on public photos |
| `scripts/rotation_bench.py` | Ready-made rotation models on the classifier's public photos |
| `scripts/duplicate_bench.py` | Duplicate detection on labeled pairs |

When an experiment is repeated or a new one is run, add its date, its method, and its limits here.
Keep a result that a later one replaces, and say what replaced it.

<!-- Repo -->

[architecture]: ./ARCHITECTURE.md
[architecture-candidate]: ./ARCHITECTURE.md#candidate-engine
[architecture-clip]: ./ARCHITECTURE.md#clip-detector
[architecture-groups]: ./ARCHITECTURE.md#groups-of-unnamed-people
[architecture-shipped]: ./ARCHITECTURE.md#shipped-classifiers
[architecture-survey]: ./ARCHITECTURE.md#existing-tools-surveyed
[operations-tools]: ./OPERATIONS.md#tool-usage

<!-- External -->

[deduper-link]: https://github.com/RazgrizHsu/immich-deduper
[dinov2-link]: https://github.com/facebookresearch/dinov2
[duarte-link]: https://huggingface.co/DuarteBarbosa/deep-image-orientation-detection
[issue-227]: https://github.com/ptr727/ImmichMerge/issues/227
[issue-311]: https://github.com/ptr727/ImmichMerge/issues/311
[issue-326]: https://github.com/ptr727/ImmichMerge/issues/326
[issue-327]: https://github.com/ptr727/ImmichMerge/issues/327
[issue-336]: https://github.com/ptr727/ImmichMerge/issues/336
[open-images-link]: https://storage.googleapis.com/openimages/web/index.html
[paddle-link]: https://huggingface.co/PaddlePaddle/PP-LCNet_x1_0_doc_ori_onnx
[rightwayup-link]: https://huggingface.co/ortusai/rightwayup
[sscd-link]: https://github.com/facebookresearch/sscd-copy-detection
[tinylens-base-link]: https://huggingface.co/tinylens/image-orientation-base
[tinylens-small-link]: https://huggingface.co/tinylens/image-orientation-small
