#!/usr/bin/env python
"""
Enter exported posts (see export_posts.py) into the Squarespace blog editor, one at a time,
as drafts with status "Needs Review". Works only through the visible editor in a Chromium window
that a person has logged into and left on Pages > Blog:

  chrome --user-data-dir=<profile outside the repo> --remote-debugging-address=127.0.0.1 \
         --remote-debugging-port=9222 https://<site>/config

  python enter_posts.py <export folder> <work folder> slug [slug ...]

The work folder holds progress.json (so a restart continues where it stopped and never makes a
second copy), transfer_log.csv (rows for the Transfer Checklist) and error screenshots.
Never publishes and never touches posts it did not create. Posts it does not handle (galleries,
unusual side-by-side layouts, posts marked for doing by hand or with missing images) are skipped
with a note. On an error it leaves the editor without saving, tries the post once more, then notes
it and goes on. It stops for good on a login page, a CAPTCHA or warning, an unexpected page, or
three failed posts in a row.
Needs: playwright
"""
import argparse
import csv
import datetime
import html as H
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

CDP = 'http://127.0.0.1:9222'
LOGO = 'OHBM Logo 400x400.jpg'
PAUSE_BETWEEN_POSTS = 20
# Slideshow posts whose images are already in an Asset Library folder named after the post slug
# (files 01-..., 02-... in slideshow order). The Gallery block (Slideshow layout) takes them from there.
GALLERY_ASSETS = {
    'verba-volant-scripta-manent-ars-permanent',
    'the-interplay-between-neuroscience-and-art',
    'ohbm-annual-meeting-matching-game',
    'you-spoke-we-listened-steering-a-new-course-with-respect-to-gender-equity',
    'bringing-great-minds-together-and-signaling-to-ohbm-in-rome-human-brain-mapping-israel-1st-conference',
    'ohbm-2017-student-and-postdoc-sig-announces-mentorship-and-career-development-initiatives',
}
# Posts whose Weebly grid gallery holds just two images: entered as two Image blocks side by side (Sin)
GRID_AS_SIDE_BY_SIDE = {
    'effective-self-management-for-early-career-researchers-in-the-natural-sciences',
    'heidi-johansen-berg-interviews-charlie-stagg',
}
# Posts whose two columns hold the same number of blocks that line up: entered row by row (Sin)
SIDE_BY_SIDE_BY_ROWS = {
    'diversity-and-equitable-representation-among-leadership-and-educational-roles-within-ohbm',
}


class Stop(Exception):
    """This post needs a person: note it."""


class Halt(Exception):
    """Something needs a person before anything else is done: stop the whole run."""


# all-caps titles, in title case (style guide: no all caps)
TITLE_CASE = {
    'a-brief-overview-of-permutation-testing-with-examples': 'A Brief Overview of Permutation Testing with Examples',
    'active-learning-proposals-encouraged-for-ohbm2018-education': 'Active Learning Proposals Encouraged for #OHBM2018 Education',
    'aperture-ohbm-community-survey': 'Aperture OHBM Community Survey',
    'brainmeoutcom': 'New! Student Activities and Networking at Brainmeout.com',
    'huff-post-science-now-hosts-articles-by-ohbm-communicationsmedia-team':
        'Huff Post Science Now Hosts Articles by OHBM Communications/Media Team',
    'ohbm-2017-abstract-highlight-novel-disease-progression-scores-and-susceptibility-loci-for-alzheimers-disease':
        'OHBM 2017 Abstract Highlight: Novel Disease Progression Scores and Susceptibility Loci for Alzheimer\u2019s Disease',
    'ohbm-annual-meeting-matching-game': 'OHBM Annual Meeting Matching Game',
    'ohbm2016-in-review': '#OHBM2016 in Review',
    'qa-with-dr-nora-volkow-ohbm-2016-keynote-speaker-series': 'Q&A with Dr. Nora Volkow: OHBM 2016 Keynote Speaker Series',
    'qa-with-dr-tim-behrens-ohbm-2016-keynote-speaker-series': 'Q&A with Dr. Tim Behrens: OHBM 2016 Keynote Speaker Series',
    'qa-with-simon-eickhoff-ohbm-2018-keynote-speaker-series': 'Q&A with Simon Eickhoff: OHBM 2018 Keynote Speaker Series',
    'the-brain-mapping-blog-is-turning-one': 'The Brain Mapping Blog Is Turning One!',
}


def plain_quotes(t):
    """Squarespace turns straight quotes in titles into curly ones: compare without the difference."""
    return t.replace('\u2019', "'").replace('\u2018', "'").replace('\u201c', '"').replace('\u201d', '"').strip()


def now():
    return datetime.datetime.now().isoformat(timespec='seconds')


# ---------------------------------------------------------------- editor primitives
class Editor:
    def __init__(self, page):
        self.page = page
        self.F = page.frame_locator('iframe#sqs-site-frame')
        self.blog_url = page.url.split('?')[0]
        if '/config/pages/' not in self.blog_url:
            raise Halt(f'start the run on Pages > Blog, not {page.url}')

    # ----- general
    def guard(self):
        """Stop on anything unexpected: login page, CAPTCHA, other site pages."""
        url = self.page.url
        if '/config/pages' not in url:
            raise Halt(f'unexpected page: {url}')
        body = self.page.locator('body').inner_text().lower()
        if 'captcha' in body or 'verify you are human' in body or 'unusual activity' in body:
            raise Halt('Squarespace is showing a check or warning')

    def vh(self):
        return self.page.evaluate('innerHeight')

    def blocks(self):
        bl = self.F.locator('.sqs-layout .sqs-block')
        return [bl.nth(i) for i in range(bl.count())]

    def layout_width(self):
        return self.F.locator('.sqs-layout').first.bounding_box()['width']

    def full_width(self, block):
        return block.bounding_box()['width'] > 0.9 * self.layout_width()

    def esc(self):
        """Close panels and deselect blocks: Escape, then a click on the empty left margin."""
        self.page.keyboard.press('Escape'); time.sleep(0.8)
        self.page.mouse.click(110, self.vh() // 2); time.sleep(1)

    def save(self):
        s = self.page.locator('button:has-text("Save")').first
        if s.inner_text().strip().lower() != 'save':
            raise Stop('Save button not found')
        if s.is_enabled():
            s.click(); time.sleep(4)
        if self.page.locator('[role=dialog], [role=alertdialog]').filter(has_text="Couldn't Save").count():
            raise Stop("Squarespace said: Couldn't Save Information")
        if s.is_enabled():
            raise Stop('Save did not complete')

    def wheel_to(self, top, bottom):
        """Scroll with the mouse wheel so that [top, bottom] is centred (the editor ignores scripted scrolling)."""
        self.page.mouse.move(150, self.vh() // 2); time.sleep(0.2)
        self.page.mouse.wheel(0, int((top + bottom) / 2 - self.vh() / 2)); time.sleep(1)

    # ----- inserting blocks
    def click_insert(self, point, from_below=False):
        sign = 1 if from_below else -1
        btn = point.locator('.sqs-layout-insert-point-button')
        point.locator('.sqs-layout-insert-point-line').evaluate("e => e.scrollIntoView({block: 'center'})"); time.sleep(1)
        for _ in range(4):
            b = btn.bounding_box(); cx, cy = b['x'] + b['width'] / 2, b['y'] + b['height'] / 2
            ln = point.locator('.sqs-layout-insert-point-line').bounding_box()
            x0 = ln['x'] + ln['width'] * 0.3
            self.page.mouse.move(x0, ln['y'] + sign * 30); time.sleep(0.4)
            self.page.mouse.move(x0, ln['y'] + sign * 4); time.sleep(0.4)
            for f in (0.6, 0.85, 1):
                self.page.mouse.move(x0 + (cx - x0) * f, ln['y'] + sign * 4 + (cy - ln['y'] - sign * 4) * f); time.sleep(0.25)
            time.sleep(0.4)
            if btn.evaluate('e => getComputedStyle(e).opacity') == '1':
                self.page.mouse.down(); time.sleep(0.1); self.page.mouse.up(); time.sleep(2)
                menu = self.F.get_by_placeholder('Search')
                if menu.count() and menu.last.is_visible():
                    return
                # the click selected the block instead of opening the block menu: deselect, try again
                self.esc()
                point.locator('.sqs-layout-insert-point-line').evaluate("e => e.scrollIntoView({block: 'center'})"); time.sleep(1)
                continue
            self.page.mouse.move(10, 300); time.sleep(0.6)
        raise Stop('block menu did not open from the insert point')

    def choose_block(self, name):
        s = self.F.get_by_placeholder('Search').last
        s.click(); self.page.keyboard.type(name, delay=90); time.sleep(1.2)
        self.F.get_by_role('button', name=name, exact=True).first.click(); time.sleep(2.5)

    @staticmethod
    def is_empty_text(block):
        """An empty Text block (an Image block's empty caption looks alike, so check the label too)."""
        label = block.locator('.sqs-block-label-tag')
        return label.count() == 1 and label.first.text_content().strip().lower() == 'text' \
            and block.locator('.tiptap p.is-editor-empty').count() == 1

    def content(self):
        """All blocks except the empty Text block kept at the end as an insertion marker."""
        bl = self.blocks()
        return bl[:-1] if bl and self.is_empty_text(bl[-1]) else bl

    def end_marker(self):
        bl = self.blocks()
        if not bl or not self.is_empty_text(bl[-1]) or not self.full_width(bl[-1]):
            raise Stop('the empty Text block that marks the end of the post is missing')
        return bl[-1]

    def insert_at_end(self, name):
        """Insert a block just above the end marker. Inserting below images or rows is unreliable
        (the image resize handle catches the click), so new blocks always go in above the marker."""
        n = len(self.content())
        mark = self.end_marker()
        mark.evaluate("e => e.scrollIntoView({block: 'center'})"); time.sleep(1)
        mb = mark.bounding_box()
        self.page.mouse.move(mb['x'] + 200, mb['y'] + mb['height'] / 2); time.sleep(0.5)
        self.page.mouse.move(mb['x'] + 200, mb['y'] + 6); time.sleep(0.8)
        pts = self.F.locator('.sqs-layout-insert-point-type-block.sqs-layout-insert-point-position-top')
        point = None
        for i in range(pts.count()):
            ln = pts.nth(i).locator('.sqs-layout-insert-point-line').bounding_box()
            if ln and abs(ln['y'] - mb['y']) < 6 and abs(ln['x'] - mb['x']) < 6 and abs(ln['width'] - mb['width']) < 6:
                point = pts.nth(i)
        if point is None:
            raise Stop('no insert point above the end marker')
        self.click_insert(point, from_below=True)
        self.choose_block(name)
        if len(self.content()) != n + 1:
            raise Stop(f'adding a {name} block did not add exactly one block')
        self.end_marker()

    def remove_end_marker(self):
        self.trash(self.end_marker())
        self.esc()

    # ----- filling blocks
    def fill_code(self, html):
        cm = self.page.locator('.cm-content').first
        cm.click(); time.sleep(0.3)
        self.page.keyboard.press('Control+a'); self.page.keyboard.press('Delete'); time.sleep(0.3)
        self.page.keyboard.insert_text(html); time.sleep(1.2)
        got = self.page.evaluate("() => [...document.querySelectorAll('.cm-content .cm-line')].map(l => l.textContent).join('\\n')")
        if got != html:
            raise Stop('code block text differs from what was entered')

    def library_pick(self, filename, folder=None):
        """In the open image library dialog, select `filename` (inside Asset folder `folder`, if given)
        and press ADD. The dialog reopens in the folder used last, so go back to All Files first."""
        lib = self.page.locator('[role=dialog]').filter(has_text='My Library').last
        time.sleep(1)
        top = lib.get_by_text('All Files', exact=True)
        if top.count() and top.first.is_visible():
            top.first.click(); time.sleep(3)
        if folder:
            lib.get_by_text(folder, exact=True).first.click(); time.sleep(4)
            tile = lib.locator(f'button[data-test=asset-item][aria-label="{filename}"]')
            if tile.count() != 1:
                raise Stop(f'"{filename}" not found in Asset folder {folder}')
            tile.scroll_into_view_if_needed(); tile.click(); time.sleep(2)
            if not lib.get_by_text(re.compile(r'^1 selected$', re.I)).count():
                raise Stop('library selection did not register')
            lib.locator('button[aria-label="add-image-button"]').click(); time.sleep(4)
            return
        lib.locator('input').first.click()
        self.page.keyboard.type(filename.rsplit('.', 1)[0], delay=60); self.page.keyboard.press('Enter'); time.sleep(3)
        tile = lib.get_by_text(filename, exact=True)
        for _ in range(40):
            if tile.count() and tile.first.is_visible():
                break
            lb = lib.bounding_box()
            self.page.mouse.move(lb['x'] + lb['width'] / 2, lb['y'] + lb['height'] / 2)
            self.page.mouse.wheel(0, 700); time.sleep(1.2)
        else:
            raise Stop(f'"{filename}" not found in the image library')
        tile.first.click(); time.sleep(2)
        if not lib.get_by_text(re.compile(r'^1 selected$', re.I)).count():
            raise Stop('library selection did not register')
        lib.locator('button[aria-label="add-image-button"]').click(); time.sleep(4)

    def upload_image(self, path):
        self.page.get_by_text('Add an Image', exact=True).click(); time.sleep(1.5)
        with self.page.expect_file_chooser() as fc:
            self.page.get_by_text('Upload file', exact=True).click()
        fc.value.set_files(str(path))
        self.wait_for_image()

    def wait_for_image(self):
        """Wait until the new Image block shows its picture and the panel offers Replace (upload finished)."""
        for _ in range(60):
            time.sleep(1)
            block = self.content()[-1]
            done = self.page.get_by_text(re.compile(r'^replace$', re.I))
            if block.locator('img').count() and done.count() and done.first.is_visible():
                time.sleep(2)
                return
        raise Stop('image did not finish loading')

    def image_from_library(self, filename):
        self.page.get_by_text('Add an Image', exact=True).click(); time.sleep(1.5)
        self.page.get_by_text(re.compile(r'^select from library$', re.I)).first.click(); time.sleep(3)
        self.library_pick(filename)
        self.wait_for_image()

    def set_caption(self, block, text):
        cap = block.locator('p[data-placeholder="Add an image description"]')
        if not cap.count():
            cap = block.get_by_text('Add an image description', exact=True)
        if not cap.count():
            raise Stop('caption field not found')
        cap.first.click(); time.sleep(0.4)
        self.page.keyboard.insert_text(text); time.sleep(0.8)
        got = ' '.join(block.locator('.tiptap').first.inner_text().split())
        if got != ' '.join(text.split()):
            raise Stop('caption not entered')

    def set_video(self, url):
        """Video block panel: Add a Video > Add video from link, paste the URL, ADD, wait for YouTube's details."""
        if 'youtube.com/' not in url and 'vimeo.com/' not in url:
            raise Stop(f'video link is not YouTube or Vimeo: {url}')
        self.page.get_by_text('Add a Video', exact=True).click(); time.sleep(1.5)
        self.page.get_by_text('Add video from link', exact=True).click(); time.sleep(1.5)
        box = self.page.get_by_placeholder('https://...')
        box.click(); self.page.keyboard.insert_text(url); time.sleep(1)
        if box.input_value() != url:
            raise Stop('video link not entered')
        self.page.locator('button').filter(has_text=re.compile(r'^\s*add\s*$', re.I)).last.click()
        for _ in range(40):
            time.sleep(1)
            src = self.page.get_by_text(re.compile(r'^(youtube|vimeo)$', re.I))
            rep = self.page.get_by_text(re.compile(r'^replace$', re.I))
            if src.count() and src.first.is_visible() and rep.count() and rep.first.is_visible():
                time.sleep(2)
                return
        raise Stop('video did not load')

    def gallery_images(self):
        """File names of the images in the (last) Gallery block of the draft, in order, without repeats."""
        got = self.F.locator('.sqs-block-gallery').last.evaluate(
            "g => [...g.querySelectorAll('img')].map(i => (i.getAttribute('data-src') || i.src || '').split('?')[0].split('/').pop())")
        return list(dict.fromkeys(n for n in got if n))

    def gallery_from_folder(self, folder, names):
        """Gallery block panel: + > Search Images > open the Asset folder, tick `names` in order, ADD.
        The gallery keeps the order in which the images were ticked."""
        add = [b for b in self.page.locator('button.add-item').all() if b.is_visible()]
        if len(add) != 1:
            raise Stop('gallery "+" button not found')
        add[0].click(); time.sleep(2)
        self.page.get_by_text('Search Images', exact=True).click(); time.sleep(4)
        lib = self.page.locator('[role=dialog]').filter(has_text='My Library').last
        lib.get_by_text(folder, exact=True).first.click(); time.sleep(4)
        if lib.locator('button[data-test=asset-item]').count() != len(names):
            raise Stop(f'Asset folder {folder} does not hold exactly {len(names)} files')
        if not lib.get_by_text('Name A-Z', exact=True).count():
            lib.get_by_text('Newest', exact=True).click(); time.sleep(1.5)
            self.page.get_by_text('Name A-Z', exact=True).last.click(); time.sleep(3)
        for k, n in enumerate(names, 1):
            tile = lib.locator(f'button[data-test=asset-item][aria-label="{n}"]')
            if tile.count() != 1:
                raise Stop(f'{n} not found in Asset folder {folder}')
            tile.scroll_into_view_if_needed(); tile.hover(); time.sleep(0.5)
            box = lib.locator(f'input[aria-label="Asset {n}"]')
            box.click(); time.sleep(0.8)
            if box.get_attribute('data-test') != 'checkbox-checked' \
                    or not lib.get_by_text(re.compile(rf'^{k} selected$', re.I)).count():
                raise Stop(f'ticking {n} did not add it to the selection')
        lib.locator('button[aria-label="add-image-button"]').click()
        for _ in range(90):
            time.sleep(1)
            if not lib.count() or not lib.is_visible():
                got = self.gallery_images()
                if got == names:
                    time.sleep(2)
                    return
        raise Stop(f'gallery images are not the {len(names)} expected, in order')

    def gallery_titles(self, names, titles):
        """Content tab of the Gallery panel: give each image a title (gear button > Edit Image > title > Save)."""
        for n, t in zip(names, titles):
            item = self.page.locator('.sqs-content-item-image').filter(has=self.page.locator(f'img[data-src$="/{n}"]'))
            if item.count() != 1:
                raise Stop(f'{n} not found in the gallery panel')
            item.scroll_into_view_if_needed(); item.hover(); time.sleep(0.8)
            item.locator('.button.image-info').click(); time.sleep(2)
            box = [b for b in self.page.locator('input[name=title]').all() if b.is_visible()]
            if len(box) != 1:
                raise Stop('image title field not found')
            box[0].click(); self.page.keyboard.press('Control+a'); self.page.keyboard.press('Delete')
            self.page.keyboard.type(t, delay=60); time.sleep(0.5)
            if box[0].input_value() != t:
                raise Stop(f'title of {n} not entered')
            self.page.locator('input.saveAndClose').last.click(); time.sleep(2)
            if box[0].is_visible():
                raise Stop('Edit Image dialog did not close')

    def check_option(self, name, on):
        el = self.page.locator(f'.sqs-check.name-{name}').last
        for _ in range(2):
            if (el.locator('.check-element.active').count() > 0) == on:
                return
            el.locator('.title').click(); time.sleep(1.5)
        raise Stop(f'could not set gallery option {name}')

    def gallery_slideshow(self):
        """Design tab: Slideshow layout, previous/next arrows on, cropping off (Sin, 16 Dec 2026)."""
        self.page.get_by_text('Design', exact=True).last.click(); time.sleep(2)
        self.page.get_by_text('Slideshow', exact=True).last.click(); time.sleep(3)
        if not self.page.locator('.sqs-check.name-controls').count():  # an option only the Slideshow layout has
            raise Stop('gallery layout did not change to Slideshow')
        self.check_option('controls', True)
        self.check_option('auto-crop', False)
        self.store_strip_height()

    def store_strip_height(self):
        """The thumbnail strip height is only saved once the slider is moved; while it is unsaved the published
        slideshow shows no thumbnails and its titles spill below it. Move the slider one step up and back."""
        f = self.page.locator('.sqs-slider.name-thumbnail-strip-height').last
        thumb = f.locator('.yui3-slider-thumb')
        thumb.scroll_into_view_if_needed(); thumb.focus(); time.sleep(0.3)
        value = lambda: int(f.inner_text().split()[0])
        before = value()
        for key, done in (('ArrowRight', lambda: value() > before), ('ArrowLeft', lambda: value() == before)):
            for _ in range(4):
                if done():
                    break
                thumb.focus(); self.page.keyboard.press(key); time.sleep(0.8)
            if not done():
                raise Stop('could not set the thumbnail strip height')

    # ----- moving blocks
    def label_of(self, block):
        bb = block.bounding_box()
        self.page.mouse.move(bb['x'] + 80, bb['y'] + 20); time.sleep(0.8)
        lb = block.locator('.sqs-block-label-tag').first.bounding_box()
        return lb['x'] + lb['width'] / 2, lb['y'] + lb['height'] / 2

    def trash(self, block):
        block.evaluate("e => e.scrollIntoView({block: 'center'})"); time.sleep(0.8)
        sx, sy = self.label_of(block)
        self.page.mouse.move(sx, sy); time.sleep(0.4); self.page.mouse.down(); time.sleep(0.3)
        for k in range(1, 8):
            self.page.mouse.move(sx + 4 * k, sy + 8 * k); time.sleep(0.08)
        time.sleep(0.8)
        t = self.F.locator('.sqs-blocktrash').first.bounding_box()
        tx, ty = t['x'] + t['width'] / 2, t['y'] + t['height'] / 2
        cx, cy = sx + 28, sy + 56
        for k in range(1, 21):
            self.page.mouse.move(cx + (tx - cx) * k / 20, cy + (ty - cy) * k / 20); time.sleep(0.06)
        time.sleep(1); self.page.mouse.up(); time.sleep(2.5)

    def visible_markers(self):
        marker = self.F.locator('.sqs-layout-insert-marker')
        out = []
        for i in range(marker.count()):
            m = marker.nth(i).bounding_box()
            if m and m['width'] > 0 and m['height'] > 0:
                out.append(m)
        return out

    def drag_below(self, block, target):
        """Drag `block` to just below `target` inside target's column. Lets go only when the editor's
        insert marker is a line along target's lower edge, as wide as target; otherwise undoes and stops."""
        vh = self.vh()
        t, a = target.bounding_box(), block.bounding_box()
        if a['y'] + 40 - (t['y'] + t['height'] - 150) > vh - 120:
            raise Stop('block to drag is too far below its target')
        self.wheel_to(t['y'] + t['height'] - 150, a['y'] + 40)
        sx, sy = self.label_of(block)
        tb = target.bounding_box()
        if not 60 < tb['y'] + tb['height'] < vh - 60:
            raise Stop('lower edge of the target is off screen')
        self.page.mouse.move(sx, sy); time.sleep(0.4); self.page.mouse.down(); time.sleep(0.3)
        for k in range(1, 6):
            self.page.mouse.move(sx + 4 * k, sy + 4 * k); time.sleep(0.08)
        cx, cy = sx + 20, sy + 20
        seen = []
        # the drop zone "below this block" lies some way above its lower edge (nearer the edge the editor
        # offers "below the whole row"): move up from the edge until the marker shows
        for off in range(6, int(max(min(tb['height'] / 2, 220), 7)), 10):
            tx, ty = tb['x'] + tb['width'] / 2, tb['y'] + tb['height'] - off
            if ty < 70:
                break
            for k in range(1, 6):
                self.page.mouse.move(cx + (tx - cx) * k / 5, cy + (ty - cy) * k / 5); time.sleep(0.05)
            cx, cy = tx, ty
            time.sleep(0.6)
            ms = self.visible_markers()
            seen.append([{k: round(v) for k, v in m.items()} for m in ms])
            mk = ms[-1] if ms else None
            if mk and abs(mk['width'] - tb['width']) < 15 and abs(mk['x'] - tb['x']) < 15 \
                    and mk['height'] < 30 and abs(mk['y'] - (tb['y'] + tb['height'])) < 40:
                self.page.mouse.up(); time.sleep(2.5)
                return
        self.page.mouse.up(); time.sleep(2)
        self.page.locator('button[aria-label="Undo"]').first.click(); time.sleep(2.5)
        tgt = {k: round(v) for k, v in tb.items()}
        raise Stop(f'could not find a drop spot below the block (undone); target {tgt}, markers seen {seen}')

    def drag_beside(self, block, target, where):
        """Drag `block` to the 'left'/'right' of `target`. Lets go only when the editor's insert marker
        covers just the target; otherwise undoes whatever the release did and stops."""
        vh = self.vh()
        target.evaluate("e => e.scrollIntoView({block: 'center', behavior: 'instant'})"); time.sleep(0.5)
        a, t = block.bounding_box(), target.bounding_box()
        top, bottom = min(a['y'], t['y']), max(a['y'] + 40, t['y'] + t['height'])
        if bottom - top < vh - 120:
            self.wheel_to(top, bottom)
        else:   # a tall target: show the block near the bottom and the lower part of the target above it
            bb = block.bounding_box()
            self.page.mouse.move(150, vh // 2); time.sleep(0.2)
            self.page.mouse.wheel(0, int(bb['y'] - 0.75 * vh)); time.sleep(1.2)
        bb = block.bounding_box()
        if not 60 < bb['y'] < vh - 60:
            raise Stop('block to drag is off screen')
        sx, sy = self.label_of(block)
        tb = target.bounding_box()
        marker = self.F.locator('.sqs-layout-insert-marker')
        self.page.mouse.move(sx, sy); time.sleep(0.4); self.page.mouse.down(); time.sleep(0.3)
        for k in range(1, 6):
            self.page.mouse.move(sx + 4 * k, sy + 4 * k); time.sleep(0.08)
        cx, cy = sx + 20, sy + 20
        # near a full-width block's edge the editor offers "beside the whole post": try further in too.
        # Keep away from the window's top and bottom, where the editor scrolls while dragging.
        for off in (120, 160, 200, 250, 300, 90):
            tx = tb['x'] + tb['width'] - off if where == 'right' else tb['x'] + off
            lo, hi = max(tb['y'] + 30, 200), min(tb['y'] + tb['height'] - 30, vh - 160)
            if lo > hi:
                break
            ty = min(max(tb['y'] + min(tb['height'] / 2, 300), lo), hi)
            for k in range(1, 16):
                self.page.mouse.move(cx + (tx - cx) * k / 15, cy + (ty - cy) * k / 15); time.sleep(0.05)
            cx, cy = tx, ty
            time.sleep(1)
            mk = None
            for i in range(marker.count()):
                m = marker.nth(i).bounding_box()
                if m and m['width'] > 0 and m['height'] > 0:
                    mk = m
            if mk and abs(mk['height'] - tb['height']) < 12 and abs(mk['y'] - tb['y']) < 60:
                self.page.mouse.up(); time.sleep(2.5)
                return
        # no good drop spot: release, then undo whatever that did
        self.page.mouse.up(); time.sleep(2)
        self.page.locator('button[aria-label="Undo"]').first.click(); time.sleep(2.5)
        raise Stop('could not find a drop spot beside the block (undone)')

    def set_split(self, left_block, right_block, left_pct):
        lb, rb = left_block.bounding_box(), right_block.bounding_box()
        if not 100 < min(lb['y'], rb['y']) < self.vh() - 200:
            # the resizer is grabbed near the top of the row: bring the top into view
            top = min(lb['y'], rb['y'])
            self.wheel_to(top, top + 200)
            lb, rb = left_block.bounding_box(), right_block.bounding_box()
        left, right = lb['x'], rb['x'] + rb['width']
        self.page.mouse.move(rb['x'] - 2, rb['y'] + min(60, rb['height'] / 2)); time.sleep(1)
        rs = self.F.locator('.sqs-resizer')
        r = None
        for i in range(rs.count()):
            bb = rs.nth(i).bounding_box()
            if bb and bb['x'] <= rb['x'] <= bb['x'] + bb['width'] and bb['y'] <= rb['y'] + 30:
                r = bb
        if r is None:
            raise Stop('no column resizer between the blocks')
        sx, sy = r['x'] + r['width'] / 2, max(r['y'], rb['y']) + 30
        tx = left + (right - left) * left_pct / 100
        self.page.mouse.move(sx, sy); time.sleep(0.5); self.page.mouse.down(); time.sleep(0.3)
        for k in range(1, 21):
            self.page.mouse.move(sx + (tx - sx) * k / 20, sy); time.sleep(0.06)
        time.sleep(0.8); self.page.mouse.up(); time.sleep(2)
        lb, rb = left_block.bounding_box(), right_block.bounding_box()
        got = 100 * lb['width'] / (rb['x'] + rb['width'] - lb['x'])
        if abs(got - left_pct) > 100 / 12:
            raise Stop(f'column split {got:.0f}% is far from {left_pct}%')
        return got

    # ----- blog list
    def list_titles(self, query):
        """Reload (the list search only refreshes after a reload), search, and return the listed titles."""
        self.page.reload(); time.sleep(8)
        self.guard()
        box = self.page.get_by_placeholder('Search').first
        box.click(); self.page.keyboard.press('Control+a'); self.page.keyboard.press('Delete')
        self.page.keyboard.type(query, delay=100); time.sleep(6)
        txt = self.page.evaluate("""() => {
          const h = [...document.querySelectorAll('*')].find(e => e.childElementCount === 0 && e.textContent.trim() === 'Blog Content');
          let n = h; for (let i = 0; i < 6; i++) n = n.parentElement;
          return n.innerText.split('Blog Overview')[1] || ''; }""")
        return [l.strip() for l in txt.split('\n') if l.strip()]

    @staticmethod
    def query(title):
        """List-search text: whole words only (a cut-off word finds nothing), no words with quotes (they may be
        curly in Squarespace), at most 60 characters: the longest such run of words in the title."""
        runs, cur = [], []
        for w in title.split():
            if any(c in w for c in '\'"\u2018\u2019\u201c\u201d'):
                runs.append(cur); cur = []
            else:
                cur.append(w)
        runs.append(cur)
        best = ''
        for r in runs:
            q = ''
            for w in r:
                if len(q) + len(w) + 1 > 60:
                    break
                q = (q + ' ' + w).strip()
            if len(q) > len(best):
                best = q
        return best or title[:60]

    def open_post(self, title):
        """From the blog list, open the post with this exact title in the editor."""
        lines = [l for l in self.list_titles(self.query(plain_quotes(title))) if plain_quotes(l) == plain_quotes(title)]
        if len(lines) != 1:
            raise Stop(f'expected one post titled "{title}" in the list, found {len(lines)}')
        self.page.get_by_text(lines[0], exact=True).first.click(); time.sleep(5)

    def edit(self):
        self.page.locator('button:has-text("Edit")').first.click(); time.sleep(5)
        if not self.blocks():
            raise Stop('editor did not open')

    def exit_editor(self):
        ex = self.page.locator('button:has-text("Exit")')
        if not (ex.count() and ex.first.is_visible()):
            return      # saving the post settings already left the editor
        ex.first.click(); time.sleep(3)
        if self.page.get_by_text('Exit Without Saving?').count():
            raise Stop('unsaved changes when leaving the editor')

    def recover(self):
        """After an error: close panels, leave the editor WITHOUT saving (back to the last saved state),
        and go back to the blog list. Escape only inside the editor: outside it, Escape walks the
        sidebar up from Blog to Pages to the dashboard."""
        self.page.mouse.up()
        oops = self.page.locator('[role=dialog], [role=alertdialog]').filter(has_text="Couldn't Save")
        if oops.count():
            print("  dismissing Squarespace's \"Couldn't Save Information\" message", flush=True)
            oops.get_by_role('button', name='OK').click(); time.sleep(2)
        ex = self.page.locator('button:has-text("Exit")')
        settings = self.page.locator('[role=dialog]').filter(has_text='Blog Post Settings')
        if (ex.count() and ex.first.is_visible()) or settings.count():
            for _ in range(2):
                self.page.keyboard.press('Escape'); time.sleep(0.8)
        lib = self.page.locator('[role=dialog]').filter(has_text='My Library')
        if lib.count() and lib.last.locator('button[aria-label="Close"]').count():
            lib.last.locator('button[aria-label="Close"]').click(); time.sleep(2)
        if settings.count():
            # unsaved settings are dropped; progress shows they were not saved
            settings.last.get_by_text(re.compile(r'^close$', re.I)).first.click(); time.sleep(3)
        if settings.count():
            raise Halt('post settings dialog would not close after an error')
        if ex.count() and ex.first.is_visible():
            ex.first.click(); time.sleep(3)
            dlg = self.page.locator('[role=dialog], [role=alertdialog]').filter(has_text='Exit Without Saving')
            if dlg.count():
                dlg.get_by_role('button', name='Exit', exact=True).click(); time.sleep(4)
        if ex.count() and ex.first.is_visible():
            raise Halt('could not leave the editor after an error')
        self.page.goto(self.blog_url); time.sleep(8)
        self.guard()

    def preview_frame(self):
        for _ in range(30):
            fs = [x for x in self.page.frames if x.name == 'sqs-site-frame' and '/blog/' in x.url]
            if fs and fs[0].evaluate("() => !!document.querySelector('.blog-item-content')"):
                return fs[0]
            time.sleep(1)
        raise Stop('preview did not load')


# ---------------------------------------------------------------- one post
def block_count(steps):
    return sum(sum(len(c['steps']) for c in s['columns']) if s['type'] == 'side_by_side' else 1 for s in steps)


def skip_reason(post):
    """Why the script leaves this post for a person, or None."""
    for w in post['check_by_hand']:
        if w.startswith('DO BY HAND'):
            return w
        if 'missing from the repo' in w:
            return 'image missing: ' + w
    for s in post['steps']:
        if s['type'] == 'gallery':
            if post['url_slug'] not in GALLERY_ASSETS:
                return 'has a gallery/slideshow'
        if s['type'] == 'side_by_side':
            if len(s['columns']) != 2 or any(not c['steps'] or any(x['type'] not in ('code', 'image', 'embed') for x in c['steps'])
                                             for c in s['columns']):
                return 'side-by-side layout other than two columns of text, image and video blocks'
        elif s['type'] not in ('code', 'image', 'embed', 'line', 'gallery', 'accordion'):
            return f'unhandled block type {s["type"]}'
    return None


def log_row(work, slug, done, notes):
    log = work / 'transfer_log.csv'
    rows = list(csv.reader(log.open())) if log.exists() else [['slug', 'done', 'notes']]
    rows = [r for r in rows if r[0] != slug] + [[slug, done, notes]]
    csv.writer(log.open('w', newline='')).writerows(rows)


class Entry:
    def __init__(self, ed, folder, work):
        self.ed, self.folder, self.work = ed, folder, work
        self.post = json.loads((folder / 'post.json').read_text(encoding='utf-8'))
        self.slug = self.post['url_slug']
        self.title = TITLE_CASE.get(self.slug, self.post['title'])
        self.images = {i['token']: i for i in self.post['images']}
        if self.slug in GRID_AS_SIDE_BY_SIDE:
            self.post['steps'] = [
                {'type': 'side_by_side', 'columns': [
                    {'width_percent': 50, 'steps': [{'type': 'image', 'image': t, 'caption': '', 'alt': ''}]}
                    for t in st['images']]}
                if st['type'] == 'gallery' and len(st['images']) == 2 else st
                for st in self.post['steps']]
        if self.slug in SIDE_BY_SIDE_BY_ROWS:
            rows = []
            for st in self.post['steps']:
                if st['type'] == 'side_by_side' and len({len(c['steps']) for c in st['columns']}) == 1:
                    rows += [{'type': 'side_by_side', 'columns': [
                        {'width_percent': c['width_percent'], 'steps': [c['steps'][r]]} for c in st['columns']]}
                        for r in range(len(st['columns'][0]['steps']))]
                else:
                    rows.append(st)
            self.post['steps'] = rows
        self.progress_file = work / 'progress.json'

    # ----- progress
    def load(self):
        p = json.loads(self.progress_file.read_text()) if self.progress_file.exists() else {}
        return p.get(self.slug, {})

    def record(self, **kw):
        p = json.loads(self.progress_file.read_text()) if self.progress_file.exists() else {}
        p.setdefault(self.slug, {}).update(kw, time=now())
        self.progress_file.write_text(json.dumps(p, indent=1))
        print(f'  {self.slug}: {kw.get("stage", "")} {kw.get("steps_done", "")}', flush=True)

    # ----- blocks
    def add_image(self, step):
        im = self.images[step['image']]
        self.ed.insert_at_end('Image')
        if im.get('reuse_from_library'):
            self.ed.image_from_library(im['reuse_from_library'])
        else:
            self.ed.upload_image(self.folder / 'images' / im['file'])
        if step.get('caption'):
            self.ed.set_caption(self.ed.content()[-1], H.unescape(re.sub(r'<[^>]+>', '', step['caption'])))
        self.ed.esc()

    def add(self, step):
        t = step['type']
        if t == 'code':
            self.ed.insert_at_end('Code'); self.ed.fill_code(step['html']); self.ed.esc()
        elif t == 'image':
            self.add_image(step)
        elif t == 'embed':
            self.ed.insert_at_end('Video'); self.ed.set_video(step['url']); self.ed.esc()
        elif t == 'line':
            self.ed.insert_at_end('Line'); self.ed.esc()
        elif t == 'gallery':
            self.add_gallery(step)
        elif t == 'accordion':
            self.add_accordion(step)

    def add_accordion(self, step):
        """Accordion block: it starts with 3 items; keep one per step item, give each a title and a
        description. The description is typed; a line starting "1. " becomes a numbered list."""
        ed, page, kb = self.ed, self.ed.page, self.ed.page.keyboard
        ed.insert_at_end('Accordion')

        def panel_button(text):
            bs = [b for b in page.locator('button').filter(has_text=text).all()
                  if b.is_visible() and b.bounding_box()['x'] > 1300]
            if len(bs) != 1:
                raise Stop(f'accordion panel: button "{text}" not found')
            return bs[0]
        items = step['items']
        for k in range(3, len(items), -1):
            page.locator(f'button[aria-label="Delete Accordion Item {k}"]').click(); time.sleep(1.5)
            if page.locator(f'button[aria-label="Delete Accordion Item {k}"]').count():
                raise Stop(f'accordion item {k} was not deleted')
        if len(items) > 3:
            raise Stop('more than 3 accordion items: not handled')
        for k, it in enumerate(items, 1):
            panel_button(f'Accordion Item {k}').click(); time.sleep(2.5)
            t = [i for i in page.locator('input').all() if i.is_visible() and i.input_value() == f'Accordion Item {k}']
            if len(t) != 1:
                raise Stop('accordion item title field not found')
            t[0].click(); kb.press('Control+a'); kb.type(it['title'], delay=50); time.sleep(0.5)
            if t[0].input_value() != it['title']:
                raise Stop('accordion item title not entered')
            d = [e for e in page.locator('.tiptap.ProseMirror').all() if e.is_visible() and e.bounding_box()['x'] > 1500]
            if len(d) != 1:
                raise Stop('accordion item description field not found')
            d[0].click(); kb.press('Control+a'); kb.press('Delete'); time.sleep(0.3)
            lines = [H.unescape(re.sub(r'<[^>]+>', '', li)) for li in re.findall(r'<li>(.*?)</li>', it['html'])]
            if not it['html'].startswith('<ol>') or not lines:
                raise Stop('accordion description: only a numbered list is handled')
            kb.type('1. ', delay=50)
            for j, line in enumerate(lines):
                if j:
                    kb.press('Enter')
                kb.type(line, delay=30)
            time.sleep(1.5)
            got = d[0].evaluate("e => e.querySelector('ol') ? [...e.querySelectorAll('ol > li')].map(l => l.innerText.trim()) : null")
            if got != lines:
                raise Stop(f'accordion description differs: {got}')
            panel_button('Back').click(); time.sleep(1.5)
        ed.esc()

    def add_gallery(self, step):
        names = self.gallery_names()
        if len(names) != len(step['images']):
            raise Stop(f'{len(names)} images downloaded for the gallery, the post has {len(step["images"])}')
        self.ed.insert_at_end('Gallery')
        self.ed.gallery_from_folder(self.slug, names)
        if step.get('titles'):
            self.ed.gallery_titles(names, step['titles'])
        self.ed.gallery_slideshow()
        self.ed.esc()

    def gallery_names(self):
        """The slideshow images as uploaded to the Asset folder named after the post: 01-..., 02-..."""
        return sorted(f.name for f in (self.work / 'galleries' / self.slug).iterdir() if re.match(r'\d\d-', f.name))

    def add_step(self, step):
        if step['type'] != 'side_by_side':
            self.add(step)
            return
        left, right = step['columns']
        # start a row with one block of each column: the first block of one column, then the other
        # column's first block dragged beside it. A video block stays put: the other block is dragged.
        lv, rv = (c['steps'][0]['type'] == 'embed' for c in (left, right))
        if lv and rv:
            raise Stop('two video blocks side by side: not handled')
        if lv or (not rv and len(left['steps']) <= len(right['steps'])):
            self.add(left['steps'][0]); self.add(right['steps'][0]); where = 'right'
        else:
            self.add(right['steps'][0]); self.add(left['steps'][0]); where = 'left'
        b = self.ed.content()
        self.ed.drag_beside(b[-1], b[-2], where)
        b = self.ed.content()
        a, z = b[-2], b[-1]
        if abs(a.bounding_box()['y'] - z.bounding_box()['y']) > 2 or self.ed.full_width(a):
            raise Stop('blocks did not end up side by side')
        self.ed.set_split(a, z, left['width_percent'])
        self.ed.esc()
        # the other blocks: each added at the end, then dragged below the last block of its column
        n = [1, 1]
        for side, col in enumerate((left, right)):
            for st in col['steps'][1:]:
                self.add(st)
                b = self.ed.content()
                row = b[-1 - sum(n):-1]
                target = row[n[0] - 1] if side == 0 else row[-1]
                self.ed.drag_below(b[-1], target)
                n[side] += 1
                b = self.ed.content()
                row = b[-sum(n):]
                cols = (row[:n[0]], row[n[0]:])
                tb = target.bounding_box()
                new = cols[side][-1].bounding_box()
                if abs(new['x'] - tb['x']) > 4 or abs(new['width'] - tb['width']) > 6 or new['y'] <= tb['y']:
                    raise Stop('block did not end up below the last block of its column')
                self.ed.esc()
        b = self.ed.content()
        row = b[-sum(n):]
        lx = {round(x.bounding_box()['x']) for x in row[:n[0]]}
        rx = {round(x.bounding_box()['x']) for x in row[n[0]:]}
        if len(lx) != 1 or len(rx) != 1 or min(rx) <= max(lx) + 100 \
                or abs(row[0].bounding_box()['y'] - row[n[0]].bounding_box()['y']) > 2:
            raise Stop(f'columns are not as expected: left x {lx}, right x {rx}')

    # ----- settings
    def featured(self):
        """(file name, Asset folder or None) of the featured image. An image that appears only in a
        slideshow was never uploaded as an Image block: take it from the slideshow's Asset folder."""
        post = self.post
        if not post['featured_image']:
            return post['featured_from_library'] or LOGO, None
        tok = next(i['token'] for i in post['images'] if i['file'] == post['featured_image'])

        def image_tokens(steps):
            for st in steps:
                if st['type'] == 'side_by_side':
                    for c in st['columns']:
                        yield from image_tokens(c['steps'])
                elif st['type'] == 'image':
                    yield st['image']
        if tok not in set(image_tokens(post['steps'])) and self.slug in GALLERY_ASSETS:
            for st in post['steps']:
                if st['type'] == 'gallery' and tok in st['images']:
                    return self.gallery_names()[st['images'].index(tok)], self.slug
        return post['featured_image'], None

    def settings(self):
        ed, page, post = self.ed, self.ed.page, self.post
        d = ed.F.locator('time.blog-meta-item--date').first
        d.evaluate("e => e.scrollIntoView({block: 'center'})"); time.sleep(1); d.click(); time.sleep(3)
        dlg = page.locator('[role=dialog]').filter(has_text='Blog Post Settings').last
        if not dlg.count():
            raise Stop('post settings did not open')
        # featured image
        if not dlg.get_by_text(re.compile(r'^remove image$', re.I)).count():
            page.get_by_text(re.compile(r'^search for images$', re.I)).first.click(); time.sleep(3)
            ed.library_pick(*self.featured())
        if not dlg.get_by_text(re.compile(r'^remove image$', re.I)).count():
            raise Stop('featured image not set')
        # excerpt
        if post['excerpt']:
            ex = dlg.locator('[contenteditable=true]').first
            ex.click(); time.sleep(0.3)
            page.keyboard.press('Control+a'); page.keyboard.press('Delete')
            page.keyboard.insert_text(post['excerpt']); time.sleep(0.8)
            if ex.inner_text().strip() != post['excerpt']:
                raise Stop('excerpt not set')
        # post URL
        url = [i for i in dlg.locator('input[type=text]').all() if i.is_visible()][0]
        if url.input_value() != self.slug:
            url.click(); page.keyboard.press('Control+a'); page.keyboard.press('Delete')
            page.keyboard.type(self.slug, delay=30); time.sleep(0.8)
        if url.input_value() != self.slug:
            raise Stop('post URL not set')
        # status
        dlg.get_by_text('Options', exact=True).first.click(); time.sleep(1.5)
        dlg.get_by_text('Status', exact=True).first.click(); time.sleep(1.5)
        dlg.get_by_text('Needs Review', exact=True).first.click(); time.sleep(1.5)
        dlg.get_by_text(re.compile(r'^save$', re.I)).first.click(); time.sleep(5)
        if page.locator('[role=dialog]').filter(has_text='Blog Post Settings').count():
            raise Stop('post settings did not close after Save')

    # ----- read back
    def verify(self):
        ed, post = self.ed, self.post
        ed.open_post(self.title)
        fr = ed.preview_frame()
        if not fr.url.split('#')[0].rstrip('/').endswith('/blog/' + self.slug):
            raise Stop(f'post URL is {fr.url}, expected /blog/{self.slug}')
        if 'Post · Needs Review' not in ed.page.locator('body').inner_text():
            raise Stop('status is not Needs Review')
        got = fr.evaluate("""() => [...document.querySelector('.blog-item-content').querySelectorAll('.sqs-block')].map(b => {
            const img = b.querySelector('img');
            return {kind: (b.className.match(/sqs-block-(code|image|video|horizontalrule|gallery|accordion)/) || [])[1],
                    src: img ? (img.getAttribute('data-src') || img.src).split('/').pop() : null,
                    text: b.textContent,
                    titles: [...b.querySelectorAll('.meta-title')].map(t => t.textContent.trim()),
                    srcs: [...b.querySelectorAll('img')].map(i => (i.getAttribute('data-src') || i.src || '').split('?')[0].split('/').pop()),
                    gjson: b.classList.contains('sqs-block-gallery') ? JSON.parse(b.getAttribute('data-block-json') || '{}') : null,
                    caption: (b.querySelector('figcaption, .image-caption') || {}).innerText || '',
                    html: b.classList.contains('sqs-block-code') ? b.querySelector('.sqs-block-content').innerHTML : ''}; })""")
        exp = []
        for st in post['steps']:
            exp += [x for c in st['columns'] for x in c['steps']] if st['type'] == 'side_by_side' else [st]
        kinds = {'code': 'code', 'image': 'image', 'embed': 'video', 'line': 'horizontalrule', 'gallery': 'gallery',
                 'accordion': 'accordion'}

        def norm(s):
            return re.sub(r'\s+', ' ', H.unescape(re.sub(r'<[^>]+>', ' ', s))).strip()
        problems = [] if len(exp) == len(got) else [f'{len(got)} blocks, expected {len(exp)}']
        for e, g in zip(exp, got):
            if kinds[e['type']] != g['kind']:
                problems.append(f"expected {e['type']}, found {g['kind']}")
            elif e['type'] == 'image':
                im = self.images[e['image']]
                want = (im.get('reuse_from_library') or im['file']).rsplit('.', 1)[0]
                if not (g['src'] or '').startswith(want):
                    problems.append(f"image {g['src']} != {want}")
                if norm(e.get('caption') or '') != norm(g['caption']):
                    problems.append('caption differs')
            elif e['type'] == 'gallery':
                gj = g['gjson'] or {}
                if (gj.get('design'), gj.get('controls'), gj.get('auto-crop')) != ('slideshow', True, False):
                    problems.append('gallery is not a Slideshow with arrows and no cropping')
                if not gj.get('thumbnail-strip-height'):
                    problems.append('thumbnail strip height not saved (no thumbnails shown)')
                if list(dict.fromkeys(n for n in g['srcs'] if n)) != self.gallery_names():
                    problems.append('gallery images differ')
                if e.get('titles') and g['titles'][:len(e['titles'])] != e['titles']:
                    problems.append(f"gallery titles are {g['titles']}")
            elif e['type'] == 'accordion':
                for it in e['items']:
                    want = [it['title']] + re.findall(r'<li>(.*?)</li>', it['html'])
                    if any(norm(w) not in norm(g['text']) for w in want):
                        problems.append('accordion text differs')
            elif e['type'] == 'code':
                if norm(e['html']) not in norm(g['html']):
                    problems.append('text differs: ' + norm(e['html'])[:50])
                for href in re.findall(r'href="([^"]+)"', e['html']):
                    if H.unescape(href) not in H.unescape(g['html']):
                        problems.append('missing link ' + href)
        if problems:
            raise Stop('read-back differs: ' + '; '.join(problems))

    # ----- the whole post
    def notes(self):
        out = []
        for w in self.post['check_by_hand']:
            if 'contributors.html' in w:
                w = 'TODO old blog (past members)'
            elif w.startswith('no byline found'):
                w = 'empty byline'
            elif w.startswith('embed:'):
                w = 'check video plays'
            elif w.startswith('slideshow of'):
                w = f'slideshow entered as a Gallery block (Slideshow), images from Asset folder {self.slug}'
            elif w.startswith('title is all caps'):
                w = 'title changed from all caps to title case'
            if w not in out:
                out.append(w)
        if self.slug in GRID_AS_SIDE_BY_SIDE:
            out.append('two-image gallery entered as two images side by side')
        if self.slug in SIDE_BY_SIDE_BY_ROWS:
            out.append('two-column layout entered row by row, each row two blocks side by side')
        if any(s['type'] == 'side_by_side' for s in self.post['steps']):
            out.append('side-by-side widths rounded to the 12-column grid')
        if any(s.get('alt') for s in self.post['steps'] if s['type'] == 'image'):
            out.append('image alt text not entered')
        return '; '.join(out)

    def run(self):
        ed, post = self.ed, self.post
        state = self.load()
        stage = state.get('stage')
        if stage == 'done':
            print(f'  {self.slug}: already done'); return
        ed.guard()
        if not stage:
            # never create a second copy
            if plain_quotes(self.title) in map(plain_quotes, ed.list_titles(ed.query(plain_quotes(self.title)))):
                raise Stop('a post with this title already exists')
            self.record(stage='creating')
            ed.page.get_by_role('button', name='Add blog post').click(); time.sleep(6)
            t = ed.F.locator('span.ProseMirror').first
            t.click(); time.sleep(0.5)
            ed.page.keyboard.type(self.title, delay=40); time.sleep(1)
            ed.save()
            if plain_quotes(t.inner_text()) != plain_quotes(self.title):
                raise Stop('title not entered')
            self.record(stage='title_saved', steps_done=0)
            state = self.load()
        elif stage == 'creating':
            raise Stop('stopped while creating: check the blog list for a stray draft before rerunning')
        else:
            ed.open_post(self.title)
            ed.edit()
        done = state.get('steps_done', 0)
        if done < len(post['steps']):
            ed.end_marker()
            have = ed.content()
            if len(have) == block_count(post['steps'][:done + 1]) and done < len(post['steps']) \
                    and post['steps'][done]['type'] != 'side_by_side':
                # the last step was saved but not recorded (e.g. Squarespace reported a failed save that went
                # through): count it; the read-back at the end checks the content
                done += 1
                self.record(stage='steps', steps_done=done)
            if len(have) != block_count(post['steps'][:done]):
                raise Stop(f'draft has {len(have)} blocks, progress says {block_count(post["steps"][:done])}')
            for k in range(done, len(post['steps'])):
                self.add_step(post['steps'][k])
                if len(ed.content()) != block_count(post['steps'][:k + 1]):
                    raise Stop(f'step {k + 1}: block count is off')
                ed.save()
                self.record(stage='steps', steps_done=k + 1)
        if self.load().get('stage') not in ('blocks_done', 'settings_saved'):
            if ed.blocks() and ed.is_empty_text(ed.blocks()[-1]):
                ed.remove_end_marker()
            if len(ed.blocks()) != block_count(post['steps']):
                raise Stop('block count is off after removing the end marker')
            ed.save()
            self.record(stage='blocks_done', steps_done=len(post['steps']))
        if self.load().get('stage') != 'settings_saved':
            self.settings()
            self.record(stage='settings_saved', steps_done=len(post['steps']))
        ed.exit_editor()
        self.verify()
        self.record(stage='done', steps_done=len(post['steps']))
        log_row(self.work, self.slug, datetime.date.today().isoformat(), self.notes())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('export', type=Path, help='output folder of export_posts.py')
    ap.add_argument('work', type=Path, help='folder for progress.json, transfer_log.csv and error screenshots')
    ap.add_argument('slugs', nargs='+')
    args = ap.parse_args()
    (args.work / 'errors').mkdir(exist_ok=True)
    failed_in_a_row = 0
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP)
        page = browser.contexts[0].pages[-1]
        page.set_default_timeout(20000)
        ed = Editor(page)
        for i, s in enumerate(args.slugs):
            print(f'[{i + 1}/{len(args.slugs)}] {s}', flush=True)
            entry = Entry(ed, args.export / s, args.work)
            if entry.load().get('stage') == 'done':
                print('  already done', flush=True); continue
            why = skip_reason(entry.post)
            if why:
                if not entry.load():
                    log_row(args.work, s, '', f'NOT ENTERED: {why}; ' + entry.notes())
                    print(f'  skipped: {why}', flush=True)
                    continue
                print(f'  {why}, but a draft was started: finishing it', flush=True)
            for attempt in (1, 2):
                try:
                    entry.run()
                    failed_in_a_row = 0
                    break
                except Halt as e:
                    shot = args.work / 'errors' / f'{s}-{datetime.datetime.now():%H%M%S}.png'
                    page.screenshot(path=str(shot))
                    print(f'HALTED at {s}: {e}\n  screenshot: {shot}', file=sys.stderr, flush=True)
                    sys.exit(2)
                except Exception as e:
                    msg = f'{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ""}'
                    shot = args.work / 'errors' / f'{s}-{datetime.datetime.now():%H%M%S}.png'
                    try:
                        page.screenshot(path=str(shot))
                    except Exception:
                        pass
                    print(f'  ERROR (attempt {attempt}): {msg}\n  screenshot: {shot}', file=sys.stderr, flush=True)
                    try:
                        ed.recover()
                    except Halt as h:
                        print(f'HALTED at {s}: {h}', file=sys.stderr, flush=True); sys.exit(2)
                    except Exception as r:
                        print(f'HALTED at {s}: could not recover: {r}', file=sys.stderr, flush=True); sys.exit(2)
                    st = entry.load()
                    stage = st.get('stage')
                    if attempt == 1 and stage not in (None, 'creating') and 'already exists' not in msg:
                        print('  trying once more', flush=True); time.sleep(5)
                        continue
                    where = {None: 'nothing created', 'creating': 'while creating: check for a stray draft'}.get(
                        stage, f"draft saved up to stage {stage}, step {st.get('steps_done', 0)}")
                    log_row(args.work, s, '', f'NOT FINISHED ({where}): {msg}; ' + entry.notes())
                    failed_in_a_row += 1
                    if failed_in_a_row >= 3:
                        print('HALTED: three posts failed in a row', file=sys.stderr, flush=True); sys.exit(2)
                    break
            if i + 1 < len(args.slugs):
                time.sleep(PAUSE_BETWEEN_POSTS)
    print('all done', flush=True)


if __name__ == '__main__':
    main()
