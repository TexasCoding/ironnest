// This Source Code Form is subject to the terms of the Mozilla Public
// License, v. 2.0. If a copy of the MPL was not distributed with this
// file, You can obtain one at https://mozilla.org/MPL/2.0/.

use crate::entities::Item;
use crate::geometry::geo_traits::Transformable;
use crate::geometry::primitives::SPolygon;
use crate::geometry::{DTransformation, Transformation};
use slotmap::new_key_type;
use std::sync::Arc;

#[cfg(doc)]
use crate::entities::Layout;

new_key_type! {
    /// Unique key for each [`PlacedItem`] in a layout.
    pub struct PItemKey;
}

/// Represents an [`Item`] that has been placed in a [`Layout`]
#[derive(Clone, Debug)]
pub struct PlacedItem {
    /// ID of the type of `Item` that was placed
    pub item_id: usize,
    /// The transformation that was applied to the `Item` before it was placed
    pub d_transf: DTransformation,
    /// The shape of the `Item` after it has been transformed and placed in a `Layout`
    pub shape: Arc<SPolygon>,
}

impl PlacedItem {
    #[must_use]
    pub fn new(item: &Item, d_transf: DTransformation) -> Self {
        Self::with_transformation(item, d_transf, &d_transf.compose())
    }

    /// [`Self::new`] with the matrix form supplied by the caller, for poses whose exact matrix is
    /// known (cardinal rotations). `transf` must be the same pose as `d_transf`.
    #[must_use]
    pub fn with_transformation(
        item: &Item,
        d_transf: DTransformation,
        transf: &Transformation,
    ) -> Self {
        let shape = item.shape_cd.transform_clone(transf);

        PlacedItem {
            item_id: item.id,
            d_transf,
            shape: Arc::new(shape),
        }
    }
}
