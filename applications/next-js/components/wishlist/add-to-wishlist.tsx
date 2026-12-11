'use client';

import { BookmarkIcon, PlusIcon } from '@heroicons/react/24/outline';
import clsx from 'clsx';
import LoadingDots from 'components/loading-dots';
import { CartProduct, Product, ProductVariants } from 'lib/dynamo/types';
import { useSearchParams } from 'next/navigation';
import { useFormState, useFormStatus } from 'react-dom';
import { addWishlistItem } from './actions';

function SubmitButton({ selectedVariantId }: { selectedVariantId: string | undefined }) {
  const { pending } = useFormStatus();
  const buttonClasses =
    'relative flex w-full items-center justify-center rounded-full bg-blue-600 p-4 tracking-wide text-white';
  const disabledClasses = 'cursor-not-allowed opacity-60 hover:opacity-60';

  if (!selectedVariantId) {
    return (
      <button
        aria-label="Please select an option"
        aria-disabled
        className={clsx(buttonClasses, disabledClasses)}
      >
        <div className="absolute left-0 ml-4">
          <BookmarkIcon className="h-5" />
        </div>
        Add To Wishlist
      </button>
    );
  }

  return (
    <button
      onClick={(e: React.FormEvent<HTMLButtonElement>) => {
        if (pending) e.preventDefault();
      }}
      aria-label="Add to cart"
      aria-disabled={pending}
      className={clsx(buttonClasses, {
        'hover:opacity-90': true,
        [disabledClasses]: pending
      })}
    >
      <div className="absolute left-0 ml-4">
        {pending ? <LoadingDots className="mb-3 bg-white" /> : <BookmarkIcon className="h-5" />}
      </div>
      Add to Wishlist
    </button>
  );
}

export function AddToWishlist({
  product,
  variants
}: {
  product: Product;
  variants: ProductVariants[];
}) {
  const [message, formAction] = useFormState(addWishlistItem, null);
  const searchParams = useSearchParams();
  const defaultVariantId = variants.length === 1 ? variants[0]?.id : undefined;
  const variant = variants[0];
  const selectedVariantId = variant?.id || defaultVariantId;

  const cartItem: CartProduct = {
    product: product,
    selectedVariant: variant,
    quantity: 1
  };

  const actionWithVariant = formAction.bind(null, cartItem);

  return (
    <form action={actionWithVariant}>
      <SubmitButton selectedVariantId={selectedVariantId} />
      <p aria-live="polite" className="sr-only" role="status">
        {message}
      </p>
    </form>
  );
}
