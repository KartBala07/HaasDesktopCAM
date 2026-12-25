// Guide text: the words and the live-value readers, kept apart from the sidebar code.
// Inline runs: a string, { t: glossary key, label? } for a term, or { b: text } for bold.
// Body items: a paragraph (string or runs), { sub: runs } for a sub-point, or { when: "vise"|"board", p|sub }.

import { fix, mm, MATERIALS } from "./dom.js";

export const CONFIRM_TEXT = "Confirm on your Desktop Mill";

const materialLabel = (key) => MATERIALS.find(([value]) => value === key)?.[1] || key || "material";
const sizeLine = (label, size) => {
  if (!Array.isArray(size) || size.length < 3) return null;
  return `${label}: ${fix(size[0], 3)} x ${fix(size[1], 3)} x ${fix(size[2], 3)} in (${mm(size[0])} x ${mm(size[1])} x ${mm(size[2])} mm).`;
};

const website = {
  tab: "Use this website",
  intro: "From a STEP file to a G-code file you can prove out on the machine. Work through the steps in order and tick each one off.",
  steps: [
    {
      id: "material",
      title: "Choose the material and how the part is held",
      body: [
        ["On the start screen, choose the material, then choose ", { b: "Vise" }, " or ", { b: "Sacrificial board" }, ". You can change both later on the Part tab. In a vise the stock is clamped in the jaws with enough ", { t: "vise_grip", label: "vise grip" }, "; on a board it is fixed to a ", { t: "spoilboard", label: "spoilboard" }, " with ", { t: "tabs", label: "tabs" }, "."],
        "The mill has only 3.2 in between table and spindle, so a tall vise can leave no room for longer tools. The app tells you when that happens.",
      ],
    },
    {
      id: "bring-in",
      title: "Bring in the part",
      body: [
        "Upload a STEP file, open one of the sample parts, or type the block dimensions for a quick stock size. The file is read on this computer.",
      ],
    },
    {
      id: "features",
      title: "Check the detected size and features",
      body: [
        ["Open the Part tab and check the detected size. Then open the Features tab and read the list of holes, ", { t: "pocket", label: "pockets" }, ", ", { t: "contour", label: "contours" }, " and ", { t: "chamfer", label: "chamfers" }, ". If something is wrong or missing, fix the model or change the orientation."],
      ],
    },
    {
      id: "orientation",
      title: "Check the recommended orientation and use it",
      body: [
        "The orientation advisor lists the ways the part can sit in the machine, best first, and marks the recommended one. Read its reasons and cautions, then use the recommended orientation unless your shop has a better reason not to. Press \"Use this orientation\" to fill in the settings, then press Re-analyze to apply them.",
      ],
    },
    {
      id: "stock-size",
      title: "Check the minimum stock size and cut your block to it",
      body: [
        ["The stock plan shows the minimum size that works and the size for your part, including the ", { t: "stock_margin", label: "stock margin" }, " and the ", { t: "facing_allowance", label: "facing allowance" }, ". Cut your block to that size. If your block is bigger, raise the stock margin and top allowance until the numbers match it, then press Re-analyze: the program assumes exactly this block."],
      ],
    },
    {
      id: "values",
      title: "Set feeds, speeds and tools",
      body: [
        ["In the Operations tab, set the tools, ", { t: "rpm", label: "spindle speeds" }, ", ", { t: "feed", label: "feeds" }, ", ", { t: "stepdown", label: "stepdown" }, " and ", { t: "stepover", label: "stepover" }, ", or keep the recommended values. Open the Tool library to check each ", { t: "collet", label: "collet" }, " and calibrate the tools with their measured diameter, length and runout."],
      ],
    },
    {
      id: "generate",
      title: "Generate the G-code and look at the toolpath",
      body: [
        ["Press Generate G-code. When it finishes, watch the toolpath in the 3D view: rapids, ", { t: "plunge", label: "plunges" }, ", cutting moves and ", { t: "peck", label: "peck drilling" }, " are drawn separately. Open the G-code tab and look through the program."],
      ],
    },
    {
      id: "findings",
      title: "Read every error and warning",
      body: [
        "Open the findings list and read every error and warning.",
        "Errors block export and cannot be acknowledged. Fix them.",
        "Acknowledge a warning only after you have read it and know why it is there.",
      ],
    },
    {
      id: "sheet",
      title: "Read the tool setup sheet",
      body: [
        ["Open the Tool setup tab and read it from start to finish. It tells you how to hold the stock, the ", { t: "stickout", label: "stickout" }, " for each tool, how to ", { t: "touch_off", label: "touch off" }, " each tool, the ", { t: "tlo", label: "H offset" }, " correction to type in and when the program stops at ", { t: "m00", label: "M00" }, "."],
      ],
    },
    {
      id: "download",
      title: "Download the .nc file",
      body: [
        "Download the combined .nc file, or one file per tool. Take the file to the machine, then open the Set up and run the mill tab in this sidebar before you cut.",
      ],
    },
  ],
};

const machine = {
  tab: "Set up and run the mill",
  intro: "Written from Haas's manual for its full-size mills and this app's own checks. Your Desktop Mill manual and your shop's rules come first.",
  steps: [
    {
      id: "safety",
      title: "Safety first",
      confirm: true,
      body: [
        "Only cut after you have been trained on this mill and signed off by your shop.",
        "Wear safety glasses. No gloves near the spindle. Tie back long hair and loose sleeves.",
        "Know where EMERGENCY STOP and FEED HOLD are before you press any button.",
        "This app is set up for dry cutting of plastics and machinable wax only. No metal, no coolant, no air blast.",
        "Never bypass a door interlock or an alarm.",
      ],
      warn: "If anything looks or sounds wrong, press FEED HOLD. If someone could be hurt, press EMERGENCY STOP.",
    },
    {
      id: "power-on",
      title: "Power on the mill",
      confirm: true,
      body: [
        "Press POWER ON and wait for the start screen.",
        "Turn EMERGENCY STOP to the right to release it.",
        "Press RESET to clear the start-up alarms.",
        "Close the doors and clear the table.",
        "Press POWER UP.",
      ],
      warn: "Automatic motion starts at once when POWER UP is pressed: the axes move to home. Keep your hands out and the doors closed.",
    },
    {
      id: "warm-up",
      title: "Warm up the spindle",
      confirm: true,
      body: [
        "If the machine has been idle for more than 4 days, run the spindle warm-up program first. Full-size mills ship with O09220, which takes about 20 minutes.",
        "On the Desktop Mill, use the warm-up procedure its own manual gives.",
        ["Do not write your own warm-up program: the Desktop Mill spindle should not run below ", { t: "rpm", label: "1500 RPM" }, "."],
      ],
    },
    {
      id: "stock",
      title: "Cut the stock to size",
      body: [
        "Cut the stock to the size shown for this job and deburr every edge.",
        "Check the length, width and thickness with calipers before you put it in the machine.",
      ],
      live: (job) => {
        if (!job) return { lines: ["No job open. Open a job to see the stock size to cut."] };
        const lines = [sizeLine("Stock", job.part?.stock), sizeLine("Part", job.part?.size)].filter(Boolean);
        return lines.length ? { lines } : null;
      },
    },
    {
      id: "hold",
      title: "Hold the stock",
      body: [
        { when: "vise", sub: [{ b: "Vise: " }, "clean the jaws and the ", { t: "parallels", label: "parallels" }, ", then set the stock on the parallels with the part up."] },
        { when: "vise", sub: ["Grip the stock exactly the depth shown, no deeper: a deeper grip puts the jaw tops into the cutter's path."] },
        { when: "vise", sub: ["Tighten the vise, then tap the stock down and check that both parallels are still tight."] },
        { when: "vise", sub: ["The jaw tops must be at least 0.10 in below the bottom of the finished part. Nothing else may be in the tool path."] },
        { when: "board", sub: [{ b: "Board: " }, "fix the stock to the ", { t: "spoilboard", label: "spoilboard" }, " and keep every clamp outside the tool path."] },
      ],
      live: (job) => {
        if (!job || !job.settings) return { lines: ["No job open, so both the vise steps and the board steps are shown."] };
        const s = job.settings;
        const underside = `This job assumes ${fix(s.fixture_height, 3)} in from the table to the stock underside. If yours differs, change "Table to stock underside" on the Part tab and generate the G-code again.`;
        if (s.workholding === "vise") {
          return {
            lines: [
              `This job: vise, ${materialLabel(s.material)}. Grip depth ${fix(s.grip_depth, 3)} in below the jaw tops.`,
              underside,
            ],
          };
        }
        return {
          lines: [
            `This job: board, ${materialLabel(s.material)}. Board thickness ${fix(s.spoilboard_thickness, 3)} in.`,
            underside,
          ],
        };
      },
    },
    {
      id: "g54",
      title: "Set the work offset G54",
      confirm: true,
      body: [
        ["X0 Y0 is the ", { b: "front-left corner" }, " of the stock. That is the ", { t: "g54", label: "G54" }, " work offset."],
        "Press OFFSET, then F4 to switch between tool offsets and work offsets. Set X and Y one after the other.",
        "Touch the left edge with HANDLE JOG, an edge finder or a pointer. Highlight G54 X and press PART ZERO SET.",
        "Then touch the front edge, highlight G54 Y and press PART ZERO SET.",
        "Then correct each value by the pointer or edge finder radius: type the radius and press ENTER to add it, and check the sign on the screen.",
        "Then type 0 for G54 Z and press F1 to set it.",
        ["G54 Z must be 0 for programs from this app: Z is carried by each tool's ", { t: "tlo", label: "length offset (H)" }, "."],
      ],
      warn: "Do not press PART ZERO SET a third time. The third press loads a Z value and can cause a crash.",
    },
    {
      id: "tlo",
      title: "Set the tool length offsets",
      confirm: true,
      body: [
        ["For each tool, load it with the ", { t: "stickout" }, " the setup sheet gives, then ", { t: "touch_off", label: "touch off" }, " on the stock top with a strip of paper."],
        ["Press OFFSET, then TOOL. Highlight the H geometry value for that tool number and press TOOL OFFSET MEASURE."],
        "Follow the Tool setup tab for the exact correction to type into each H offset. Facing removes the stock top, so H needs a correction.",
        "H number = T number. A mismatch raises alarm 332 when Setting 15 is on.",
      ],
      live: (job) => {
        if (!job) return { lines: ["No job open. Open a job to see its tools."] };
        const setup = job.setup || [];
        if (!setup.length) return { lines: ["No tools yet. Generate G-code to get the setup sheet and tool list."] };
        return {
          lines: [`This job loads ${setup.length} ${setup.length === 1 ? "tool" : "tools"}:`],
          list: setup.map((s) => `T${s.t}, H${String(s.h).padStart(2, "0")}: ${s.title}`),
        };
      },
    },
    {
      id: "load-program",
      title: "Load the program",
      confirm: true,
      body: [
        "Put the .nc file on a USB stick or a network share.",
        "Press LIST PROGRAM, open the USB tab, highlight the file and press F2 to copy it to MEMORY.",
        "In MEMORY, highlight the file and press SELECT PROGRAM.",
        "Check that the O number and the header comments match this job.",
      ],
      live: (job) => {
        if (!job) return { lines: ["No job open."] };
        const units = job.settings?.output_units === "mm"
          ? "Setting 9 must be METRIC (the program starts with G21)."
          : "Setting 9 must be INCH (the program starts with G20).";
        const program = job.programs?.combined;
        if (!program) return { lines: ["No program generated yet. Generate G-code and download it first.", units] };
        return { lines: [`This job's program file: ${program.name}.`, units] };
      },
    },
    {
      id: "prove-out",
      title: "Prove the program out",
      confirm: true,
      body: [
        "First touch off every tool on the raw stock top (Z0), so all the H offsets are set before the dry run. During the real cut, touch off again at each tool change as the setup sheet says.",
        ["For the ", { t: "dry_run", label: "dry run" }, " take the stock out of the vise or off the board, so nothing can be cut, and run the whole program with every tool."],
        "Or raise the work offset: add the program's deepest cut plus 0.1 in to G54 Z. The head has little spare travel, so if the control gives an over-travel alarm, take the stock out instead.",
        "Press GRAPHICS, then press CYCLE START to draw the program. Nothing moves; check the shape of the path on the screen.",
        ["Turn ", { t: "single_block", label: "SINGLE BLOCK" }, " on and set RAPID to 5%."],
        "Keep one hand on FEED HOLD and watch every move. At each Z move, compare the distance to go on the screen with the real gap between the tool tip and the part.",
      ],
      warn: "Verify clearance and Z zero before CYCLE START.",
      live: (job) => {
        const minZ = job?.validation?.stats?.min_z;
        if (typeof minZ !== "number" || !Number.isFinite(minZ)) return null;
        return { lines: [`Deepest cut in this program: Z${fix(minZ)} in.`] };
      },
    },
    {
      id: "cut",
      title: "Cut the part",
      confirm: true,
      body: [
        "Cut wax first, then the real material.",
        "Close the doors and press CYCLE START. Stay at the machine for the whole program.",
        ["At each ", { t: "m00" }, " the machine stops and waits. Change the tool and touch off again exactly as the setup sheet says, then press CYCLE START."],
        ["Watch and listen for ", { t: "chatter" }, ". Press FEED HOLD if anything looks or sounds wrong; press EMERGENCY STOP in an emergency."],
      ],
      warn: "Restore the work offset you raised for the dry run before you cut. Put the stock back and check the grip and G54 again if you took it out.",
    },
    {
      id: "finish",
      title: "Finish and clean up",
      confirm: true,
      body: [
        "Wait until the spindle has stopped, then open the doors.",
        "Brush the chips away. Never use your hands.",
        { when: "vise", sub: ["In a vise the part is still joined to the grip stock underneath. Turn it over, hold it by the finished sides and face that grip stock off as a second ", { t: "setup", label: "setup" }, ". This app does not program that second setup."] },
        "Clean the machine and put the tools away.",
        "Power the machine off the way its own manual says.",
      ],
      live: (job) => {
        if (!job || job.settings?.workholding !== "vise") return null;
        const grip = (Number(job.settings.grip_depth) || 0) + 0.1;
        return { lines: [`This job leaves ${fix(grip, 3)} in of grip stock under the part to face off in the second setup.`] };
      },
    },
  ],
};

export const GUIDES = { website, machine };
