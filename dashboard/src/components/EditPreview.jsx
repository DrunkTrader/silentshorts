import React, { forwardRef } from 'react';
import { Player } from '@remotion/player';
import { ClipEdit } from '../remotion/compositions/ClipEdit';
import { PREVIEW_FPS } from '../lib/editPreview';

const FILL = { width: '100%', height: '100%' };

// Plays the edit straight from the files on disk; nothing is rendered. The ref
// is the Remotion player's.
const EditPreview = forwardRef(function EditPreview({ composition, initialFrame = 0 }, ref) {
    const { size, frames, props } = composition;
    return (
        <Player
            ref={ref}
            component={ClipEdit}
            inputProps={props}
            durationInFrames={frames}
            fps={PREVIEW_FPS}
            compositionWidth={size.width}
            compositionHeight={size.height}
            initialFrame={Math.min(initialFrame, frames - 1)}
            moveToBeginningWhenEnded={false}
            style={FILL}
            controls
            // The editor owns the keyboard. With its own space key on, the player also
            // takes the focus when it appears, out of the field being typed in.
            spaceKeyToPlayOrPause={false}
        />
    );
});

export default EditPreview;
