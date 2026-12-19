# Local inference, municipal search, and Discord approvals

Run AIHawk on a Linux host that can reach your local llama.cpp inference server. The preset uses `Qwen3.6-35B-A3B-Q4_K_M` to read the résumé and rank jobs. Press `v` on a result to get a review from `GLM-4.7-Flash-Q4_K_M`, covering relevant résumé experience, requirements to check, and pay stated in the posting. The review appears alongside the original posting. The ranking continues to use Qwen’s score.

## Launch on Linux

Place this checkout on the Linux host, with Python 3.11 or newer and the `venv` module. The launcher installs the checkout into its own Python environment and creates `.aihawk/micro/aihawk.yaml` on the first run. The résumé path is on the Linux host.

```sh
sh run-local-inference.sh --setup-only
sh run-local-inference.sh /path/to/MunicipalResume.pdf
```

Omit the résumé argument on later launches to use the imported copy. Press `i` to read a posting and `c` on its details screen to copy the link. The link appears as text as well, for terminals that handle clipboard copying differently. Open the listing to apply manually.

The pilot uses AIHawk’s public feed with a 30-day lookback and a hard $70,000 annual base-pay floor. The low end of a listed range must meet the floor. `?` flags a posting for pay review when the minimum is unknown. For hourly pay, AIHawk uses the stated weekly hours or the standard 40-hour workweek when hours are missing. Part-time hourly postings with unspecified hours stay flagged unless the pay falls short even at 40 hours. [Bureau of Labor Statistics annual wage calculation](https://www.bls.gov/opub/hom/oews/calculation.htm)

The initial sync can take several minutes. The search looks from Wood Dale through Elgin and Crystal Lake and requires postings to list Illinois or IL in their location. Check current vacancy status, pay, and closing dates with the employer. The public feed’s coverage of municipal and school-district portals varies.

## Compare résumés

Run one comparison on AI-Core using the same public feed, local models, and workspace settings as the terminal search. Qwen scores each résumé individually. The Markdown report shows one row per posting, the highest fit score, and the résumé that earned it. Ties use the order of résumé arguments. Scores below 3/5 are hidden. Unknown pay is marked for manual review.

```sh
sh run-local-inference.sh --report "$HOME/municipal-report.md" \
  --compare-resume /path/to/MunicipalResume.pdf \
  --compare-resume /path/to/SecResume.pdf \
  --compare-resume /path/to/SysadminResume.pdf
```

Use `--from-results /path/to/results.json` instead of the résumé arguments to rebuild a report from a previous three-résumé run. This rechecks the posting sources and applies the current filters to the saved scores. When present, the sibling résumé workspaces supply posting text from their existing SQLite stores. If a saved export only contains titles and pay, the report records that limitation. Postings newly discovered during a rebuild receive scores in a fresh résumé comparison.

## On-demand U.S. search and Discord alerts

Use a private text channel limited to you and your bot. On the bot page in the Discord developer portal, enable Message Content Intent. In the channel, allow the bot to view messages, read history, send messages and embed links. Run the following in the project directory on the Linux host. Skip the first two commands if already configured. Enter credentials at the hidden prompts on the host.

```sh
sh run-local-inference.sh --configure-discord
sh run-local-inference.sh --configure-discord-bot
sh run-local-inference.sh --discord-bot
```

Use one bot process per workspace. If a service already runs the bot, restart that service after an upgrade. The bot polls only the configured webhook channel and accepts commands only from the individual application owner. It ignores messages already present at the first start and commands older than ten minutes.

### Discord commands

| Send in the private channel | What happens |
| --- | --- |
| `status` or `help` | Check the effective mode, active work and job counts, or show the commands. |
| `search` | Search nearby and U.S. remote jobs with the existing settings. |
| `search remote network engineer` | Require remote wording in the location and both title terms. Use up to six terms. |
| `search local support` | Look for nearby jobs without remote wording. Omit the location keyword to cover both. |
| `results`, `results 2` | Browse pending matches from the latest search, including 3/5 jobs, five per page. |
| `queue`, `queue 2` | Reopen job cards, including paused applications and completed trials. |
| `history` | Browse submissions, uncertain outcomes, skips and dry runs. |
| `auto apply 3` | Preview up to three eligible jobs. Choose 1–5. The default is three. |

The search automatically posts new matches rated 4/5 or better. Use Discord’s **Reply** on a specific card. Send `details` for a posting excerpt, `skip` to exclude that requisition from future shortlists, or `apply` to process it. In live mode, **apply can submit immediately**. A paused Greenhouse application can ask for missing answers. Reply to each question with text, a choice number or several numbers separated by commas when allowed. For numeric options, use the actual value. The last answer resumes that job. Reply `questions` on a job card to see outstanding questions again. A change of mode needs a fresh job card from `queue`.

**Auto apply** uses the last completed search from the past 24 hours. Jobs must still be pending, score at least 4/5, meet the higher of $70,000 or your configured starting base floor, and have no remote-location warning. The preview can include unverified leads. Review the job titles, employers, pay and vacancy status. Reply `confirm` directly to that preview within ten minutes to process only those jobs one at a time. A replacement preview, a new search, a mode change or a restart invalidates it. Skipped or already approved jobs are left alone. There is no recurring approval. For a dry run, the bot pins the approval to trial mode even if settings change before the worker starts.

**Privacy.** Job cards show the suggested résumé filename. Discord retains messages, including your replies. Answers are also saved in `saved-answers.yaml` in the private workspace. The bot reports whether each answer applies to a job, employer or matching question across employers. Pay and availability answers default to one job. Reply `forget` to the saved-answer receipt to remove that local answer, or `everywhere` to widen its use. This does not erase channel history or change a running application. Keep sensitive information out of chat. Complete unsupported fields, legal attestations, sign-in and verification on the employer site. Check the employer directly for any unconfirmed result.

### Desktop search and optional webhook alerts

Run `sh run-job-search.sh` on the Linux host. From Windows, set `AIHAWK_SSH_TARGET` to your SSH user and host, then run `run-job-search-on-ai-core.ps1`. Pass `-Latest` to retrieve the current report. The search uses the three approved résumés in `candidate-profile.yaml` and the configured local inference endpoint. It scores up to 30 postings per run after screening the U.S. feed and configured public boards for early- and mid-career roles. Titles explicitly marked Senior or Sr. are skipped. The report shows scores of 3/5 or higher, a résumé recommendation, vacancy verification, and pay to review. The launcher saves it in `.aihawk/reports/latest-us-it-search.md` on the Linux host.

For alerts, create an incoming webhook in your chosen Discord text channel. Run `sh run-local-inference.sh --configure-discord` on the Linux host. Paste the webhook URL at the hidden prompt. In webhook-only mode, searches send new 5/5 results, including pay and vacancy status, with one alert per posting per webhook. Discord receives public posting details only. The report is saved before alerts are sent. If Discord explicitly rejects a batch, a later search can retry it. Delivery that times out or returns a server error is recorded as uncertain to prevent duplicates. [Discord webhook setup](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks)

The built-in bot runs the same launcher as the desktop shortcut. The launcher takes a search lock and saves the report on the host. For a filtered command-line run use `sh run-job-search.sh --query "remote network engineer"`. The optional Hermes gateway is unnecessary for the built-in bot.

## Applied jobs and municipal sources

Edit `applied-jobs.yaml` in the local workspace. Put an employer under `employers` to hide its openings and a specific posting URL under `jobs` to hide that requisition. The example list is empty. The launcher copies the initial file once. All three résumé comparisons use the same list. The municipal preset also filters internship, seasonal, and explicitly temporary or fixed-term postings.

`municipal-sources.yaml` is the short list of public boards to read. GovernmentJobs uses public search results and `JobPosting` JSON-LD from individual listings. Frontline uses the district’s public posting response and reads its HTML fragments as data. IML uses its public classifieds and posts results as leads. The connectors use bounded HTTP requests, with no browser or credentials. The U-46 board is scoped to Information Services. When upgrading a workspace with `IT Specialist` among its title filters, the launcher also adds `Technology Specialist` and `Technical Support Services` to cover district job titles. Add a district by supplying its public Frontline `Output.asp` URL, employer name, and city. [U-46 careers](https://www.u-46.org/page/careers) · [GovernmentJobs](https://www.governmentjobs.com/jobs) · [Illinois Municipal League classifieds](https://www.iml.org/classifieds)

“Employer-verified vacancy” requires a positive listing signal from the employer’s portal during the run. GovernmentJobs requires a matching detail record and a current closing date. Frontline requires a current listing with its own Apply control. The report also checks a bounded set of shortlisted Workday jobs using AIHawk’s existing public detail endpoint. IML ads, cached results, and sources with an unclear status stay unverified unless an exact employer-side match supplies evidence. Verification is a point-in-time check. GovernmentJobs searches cover the first result page per configured query, and attachments and portals that require a login are outside the scan. Reposts on unrelated sites may remain separate when their identity is ambiguous.

## Model settings

The [local model preset](../examples/micro-models.yaml) uses `http://127.0.0.1:8080/v1`. Set the base URL to the private address of your inference server when it runs on another host. To update a workspace, edit `.aihawk/micro/aihawk.yaml` and restart the app. `model` is the primary model. `quick_model` and `decision_model` default to that ID. Clear `review_model` to turn off on-demand review. If the server uses authentication, set `AIHAWK_LOCAL_API_KEY` in the shell launching AIHawk.

The endpoint needs to accept JSON-schema responses on `/v1/chat/completions`. The local inference preset disables thinking for these structured requests and caps their output. The client accepts numeric loopback or private LAN addresses. It sends the résumé and job-scoring prompts to the configured model server. Local mode skips analytics and commercial account checks.

## Application approval queue

The queue uses AIHawk’s upstream Playwright/MCP form engine and the same workspace database as the search. Press **A** on a result to place it in the queue, or **P** to reopen the queue. Approve or reject an individual row with **A** or **R** inside the queue. Approval authorizes submission when the workspace is in live mode. **X** processes approved jobs one at a time. **O** opens the selected posting for exceptional questions. **S** on the main screen opens application history.

Review `candidate-profile.yaml` in the local workspace. Set the paths of your three résumé files and supply only verified facts and application answers. Set `verified: true` after review. Qwen reads all three résumés side by side against the posting on each application and picks the best fit. Cover letters include the job title, employer, and relevant verified statements from the profile. Supplemental answers use exact profile values or verified statements. Keep credentials, identity numbers, medical information and legal answers out of the profile.

Run the browser validation on the Linux host that will run AIHawk. It opens a synthetic form, uses the local model and the upstream browser engine to fill it, and checks that it reached the submit control without a submission. The host needs the upstream browser and either a desktop session or a temporary display. The llama.cpp endpoint needs OpenAI-compatible tool calling in addition to structured responses. [llama.cpp function-calling documentation](https://github.com/ggml-org/llama.cpp/blob/master/docs/function-calling.md)

```sh
sh run-local-inference.sh --validate-applications
```

On AI-Core over SSH, use `xvfb-run -a sh run-local-inference.sh --validate-applications` for validation and `xvfb-run -a sh run-local-inference.sh` for the terminal interface with browser support. `xvfb-run` provides a temporary display for the upstream browser. AIHawk still uses the existing workspace and the configured local model for inference.

`local_application_mode` defaults to `dry-run`. A dry run against a real portal reads the form and prepares answers without typing candidate data, uploading a résumé, or clicking Submit. To allow submissions for explicitly approved jobs, set `local_application_mode: live` in `aihawk.yaml` after the synthetic validation passes for that endpoint and model, then restart AIHawk. The `AIHAWK_DRY_RUN` environment setting forces dry-run behavior. The app processes approved rows only when you start the queue.

CAPTCHA, MFA, sign-in, legal attestations, sensitive fields, and missing answers need a manual step. The queue records the reason and moves on. Update verified profile data before approving an eligible paused row again, or finish directly on the employer’s site. The local workflow supports same-site forms with an explicit final submit control. Portals requiring cross-site redirects, custom controls, or multi-step applications may need manual completion. Each live attempt has a seven-minute limit. AIHawk loads the local model before that limit starts. Once data entry begins, AIHawk reserves the requisition in SQLite so a crash or unclear outcome cannot cause an automatic repeat. On Greenhouse forms, which AIHawk fills by rule, a stop before the Submit button is known to have sent nothing, so the reservation is released, the attempt is returned, and you can approve the job again. A confirmed submission stores the receipt text and confirmation ID when available. Check the employer before taking action on an unconfirmed row.

## Windows fallback

The [Windows launcher](../run-local.ps1) can start the portable Qwen model if you need to run the pilot on the PC. It expects the project’s `.venv`, the Windows CPU x64 llama.cpp runtime under `.aihawk/smoke-runtime/llama`, and `qwen2.5-1.5b-instruct-q4_k_m.gguf` under `.aihawk/smoke-runtime`. [llama.cpp releases](https://github.com/ggml-org/llama.cpp/releases) · [Qwen model files](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/tree/main)
